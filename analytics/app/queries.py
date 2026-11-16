from datetime import datetime, timedelta, timezone
from decimal import Decimal

from . import metrics


RECURRING = "('active', 'overdue')"


class AnalyticsQueries:
    def __init__(self, client):
        self.client = client

    def metric(self, route, organization_id, currency, start, end, interval):
        periods = metrics.boundaries(start, end, interval)
        if route == "overview":
            return self.overview(organization_id, currency, start, end)
        if route == "revenue/timeseries":
            rows = self.client.query(
                """SELECT date, amount
                   FROM revenue_daily
                   WHERE organization_id = {organization_id:UInt64}
                     AND currency = {currency:String}
                     AND date >= toDate({start:DateTime64(6)})
                     AND date < toDate({end:DateTime64(6)})
                   ORDER BY date""",
                parameters=self._parameters(organization_id, currency, start, end),
            ).result_rows
            return metrics.revenue(rows, periods)
        if route == "mrr/movement":
            rows = self.client.query(
                """SELECT date, new, churn, reactivation
                   FROM mrr_movement_daily
                   WHERE organization_id = {organization_id:UInt64}
                     AND currency = {currency:String}
                     AND date >= toDate({start:DateTime64(6)})
                     AND date < toDate({end:DateTime64(6)})
                   ORDER BY date""",
                parameters=self._parameters(organization_id, currency, start, end),
            ).result_rows
            return metrics.movement(rows, periods)
        if route == "subscriptions/timeseries":
            return self.subscriptions(organization_id, currency, start, end, periods)
        if route == "subscriptions/funnel":
            return self.funnel(organization_id, currency, start, end)
        if route == "churn":
            return self.churn(organization_id, currency, start, end)
        if route == "payments/health":
            return self.payment_health(organization_id, currency, start, end, periods)
        if route == "plans/breakdown":
            return self.plans(organization_id, currency, start, end)
        return self.cohorts(organization_id, currency, start, end)

    def _parameters(self, organization_id, currency, start, end):
        return {"organization_id": organization_id, "currency": currency, "start": start, "end": end}

    def overview(self, organization_id, currency, start, end):
        mrr, customers, active, trials = self.client.query(
            f"""SELECT
                    coalesce(sumIf(mrr, status IN {RECURRING}), 0),
                    uniqExactIf(customer_id, status IN {RECURRING}),
                    countIf(status = 'active'),
                    countIf(status = 'trial')
                FROM (
                    SELECT
                        subscription_id,
                        argMax(customer_id, tuple(occurred_at, state_priority, toString(event_id))) AS customer_id,
                        argMax(status, tuple(occurred_at, state_priority, toString(event_id))) AS status,
                        sum(mrr_delta) AS mrr
                    FROM subscription_history
                    WHERE organization_id = {{organization_id:UInt64}}
                      AND currency = {{currency:String}}
                      AND occurred_at < {{end:DateTime64(6)}}
                    GROUP BY subscription_id
                )""",
            parameters=self._parameters(organization_id, currency, start, end),
        ).result_rows[0]
        collected = self.client.query(
            """SELECT coalesce(sum(amount), 0)
               FROM revenue_daily
               WHERE organization_id = {organization_id:UInt64}
                 AND currency = {currency:String}
                 AND date >= toDate({start:DateTime64(6)})
                 AND date < toDate({end:DateTime64(6)})""",
            parameters=self._parameters(organization_id, currency, start, end),
        ).result_rows[0][0]
        opening = self.client.query(
            """SELECT coalesce(sum(net), 0)
               FROM mrr_movement_daily
               WHERE organization_id = {organization_id:UInt64}
                 AND currency = {currency:String}
                 AND date < toDate({start:DateTime64(6)})""",
            parameters=self._parameters(organization_id, currency, start, end),
        ).result_rows[0][0]
        daily = {row[0]: Decimal(row[1]) for row in self.client.query(
            """SELECT date, net
               FROM mrr_movement_daily
               WHERE organization_id = {organization_id:UInt64}
                 AND currency = {currency:String}
                 AND date >= toDate({start:DateTime64(6)})
                 AND date < toDate({end:DateTime64(6)})
               ORDER BY date""",
            parameters=self._parameters(organization_id, currency, start, end),
        ).result_rows}
        current = Decimal(opening)
        sparkline = []
        day = start.date()
        while day < end.date():
            current += daily.get(day, Decimal(0))
            sparkline.append({"date": day.isoformat(), "mrr": metrics.amount(current)})
            day += timedelta(days=1)
        rolling = self.churn(organization_id, currency, end - timedelta(days=30), end)
        return {
            "mrr": metrics.amount(mrr), "collected": metrics.amount(collected),
            "active_subscriptions": int(active), "trials": int(trials),
            "arpu": metrics.amount(Decimal(mrr) / customers if customers else 0),
            "sparkline": sparkline, "churn_rate_30d": rolling["logo_churn"],
        }

    def subscriptions(self, organization_id, currency, start, end, periods):
        boundary_strings = [right.isoformat() for _, right in periods]
        rows = self.client.query(
            """WITH boundary_rows AS (
                    SELECT
                        arrayJoin({boundaries:Array(String)}) AS boundary_text,
                        parseDateTime64BestEffort(boundary_text) AS boundary
                )
                SELECT
                    boundary_text,
                    countIf(status = 'active'),
                    countIf(status = 'trial'),
                    countIf(status = 'overdue'),
                    countIf(status = 'canceled')
                FROM (
                    SELECT
                        boundary_text,
                        boundary,
                        subscription_id,
                        argMax(status, tuple(occurred_at, state_priority, toString(event_id))) AS status
                    FROM boundary_rows
                    CROSS JOIN subscription_history
                    WHERE organization_id = {organization_id:UInt64}
                      AND currency = {currency:String}
                      AND occurred_at < boundary
                    GROUP BY boundary_text, boundary, subscription_id
                )
                GROUP BY boundary_text, boundary
                ORDER BY boundary""",
            parameters={"organization_id": organization_id, "currency": currency, "boundaries": boundary_strings},
        ).result_rows
        states = {row[0]: row[1:] for row in rows}
        events = self.client.query(
            """SELECT
                    toDate(occurred_at) AS date,
                    countIf(event_type = 'subscription.created'),
                    countIf(event_type = 'subscription.canceled')
                FROM subscription_history
                WHERE organization_id = {organization_id:UInt64}
                  AND currency = {currency:String}
                  AND occurred_at >= {start:DateTime64(6)}
                  AND occurred_at < {end:DateTime64(6)}
                GROUP BY date
                ORDER BY date""",
            parameters=self._parameters(organization_id, currency, start, end),
        ).result_rows
        event_buckets = metrics.bucket_rows(events, periods, 2)
        result = []
        for (left, right), (_, new, canceled) in zip(periods, event_buckets, strict=True):
            active, trial, overdue, canceled_state = states.get(right.isoformat(), (0, 0, 0, 0))
            result.append({
                "date": left.date().isoformat(), "active": int(active), "trial": int(trial),
                "overdue": int(overdue), "canceled": int(canceled_state),
                "new": int(new), "canceled_count": int(canceled),
            })
        return result

    def funnel(self, organization_id, currency, start, end):
        trials, converted = self.client.query(
            """SELECT
                    countIf(created_at >= {start:DateTime64(6)} AND created_at < {end:DateTime64(6)}),
                    countIf(created_at >= {start:DateTime64(6)} AND created_at < {end:DateTime64(6)}
                            AND activated_at >= created_at AND activated_at < {end:DateTime64(6)})
                FROM (
                    SELECT
                        subscription_id,
                        minIf(occurred_at, event_type = 'subscription.created' AND status = 'trial') AS created_at,
                        minIf(occurred_at, event_type = 'subscription.activated') AS activated_at
                    FROM subscription_history
                    WHERE organization_id = {organization_id:UInt64}
                      AND currency = {currency:String}
                      AND occurred_at < {end:DateTime64(6)}
                    GROUP BY subscription_id
                )""",
            parameters=self._parameters(organization_id, currency, start, end),
        ).result_rows[0]
        return {"trials": int(trials), "converted": int(converted), "conversion_rate": converted / trials if trials else 0}

    def churn(self, organization_id, currency, start, end):
        """measure losses from the recurring customer and MRR cohort open at start"""
        opening_customers, lost_customers, opening_mrr, lost_mrr = self.client.query(
            f"""SELECT
                    countIf(opening_subscriptions > 0),
                    countIf(opening_subscriptions > 0 AND ending_subscriptions = 0),
                    coalesce(sum(opening_mrr), 0),
                    coalesce(sum(lost_mrr), 0)
                FROM (
                    SELECT
                        customer_id,
                        countIf(opening_status IN {RECURRING}) AS opening_subscriptions,
                        countIf(ending_status IN {RECURRING}) AS ending_subscriptions,
                        sumIf(opening_value, opening_status IN {RECURRING}) AS opening_mrr,
                        sumIf(canceled_value, opening_status IN {RECURRING}) AS lost_mrr
                    FROM (
                        SELECT
                            subscription_id,
                            argMax(customer_id, tuple(occurred_at, state_priority, toString(event_id))) AS customer_id,
                            argMaxIf(status, tuple(occurred_at, state_priority, toString(event_id)), occurred_at < {{start:DateTime64(6)}}) AS opening_status,
                            argMaxIf(status, tuple(occurred_at, state_priority, toString(event_id)), occurred_at < {{end:DateTime64(6)}}) AS ending_status,
                            sumIf(mrr_delta, occurred_at < {{start:DateTime64(6)}}) AS opening_value,
                            -sumIf(mrr_delta, event_type = 'subscription.canceled'
                                              AND occurred_at >= {{start:DateTime64(6)}}
                                              AND occurred_at < {{end:DateTime64(6)}}) AS canceled_value
                        FROM subscription_history
                        WHERE organization_id = {{organization_id:UInt64}}
                          AND currency = {{currency:String}}
                          AND occurred_at < {{end:DateTime64(6)}}
                        GROUP BY subscription_id
                    )
                    GROUP BY customer_id
                )""",
            parameters=self._parameters(organization_id, currency, start, end),
        ).result_rows[0]
        voluntary, non_payment = self.client.query(
            """SELECT
                    countIf(canceled_reason = 'voluntary'),
                    countIf(canceled_reason = 'non_payment')
                FROM subscription_history
                WHERE organization_id = {organization_id:UInt64}
                  AND currency = {currency:String}
                  AND event_type = 'subscription.canceled'
                  AND occurred_at >= {start:DateTime64(6)}
                  AND occurred_at < {end:DateTime64(6)}""",
            parameters=self._parameters(organization_id, currency, start, end),
        ).result_rows[0]
        return {
            "logo_churn": lost_customers / opening_customers if opening_customers else 0,
            "revenue_churn": float(Decimal(lost_mrr) / Decimal(opening_mrr)) if opening_mrr else 0,
            "opening_customers": int(opening_customers), "opening_mrr": metrics.amount(opening_mrr),
            "voluntary_cancellations": int(voluntary), "non_payment_cancellations": int(non_payment),
        }

    def payment_health(self, organization_id, currency, start, end, periods):
        """use first-failure cohorts for rate and in-window recovered cash for amount"""
        successful, failed, recovered_amount = self.client.query(
            """SELECT
                    countIf(event_type = 'payment.succeeded'),
                    countIf(event_type = 'payment.failed'),
                    coalesce(sumIf(amount, event_type = 'payment.succeeded' AND is_recovery = 1), 0)
                FROM billing_events_dedup
                WHERE organization_id = {organization_id:UInt64}
                  AND currency = {currency:String}
                  AND event_type IN ('payment.succeeded', 'payment.failed')
                  AND occurred_at >= {start:DateTime64(6)}
                  AND occurred_at < {end:DateTime64(6)}""",
            parameters=self._parameters(organization_id, currency, start, end),
        ).result_rows[0]
        cohort, recovered = self.client.query(
            """SELECT
                    countIf(first_failed >= {start:DateTime64(6)} AND first_failed < {end:DateTime64(6)}),
                    countIf(first_failed >= {start:DateTime64(6)} AND first_failed < {end:DateTime64(6)}
                            AND recovered_at >= first_failed AND recovered_at < {end:DateTime64(6)})
                FROM (
                    SELECT
                        invoice_id,
                        minIf(occurred_at, event_type = 'payment.failed') AS first_failed,
                        minIf(occurred_at, event_type = 'payment.succeeded' AND is_recovery = 1) AS recovered_at
                    FROM billing_events_dedup
                    WHERE organization_id = {organization_id:UInt64}
                      AND currency = {currency:String}
                      AND event_type IN ('payment.succeeded', 'payment.failed')
                      AND occurred_at < {end:DateTime64(6)}
                    GROUP BY invoice_id
                )""",
            parameters=self._parameters(organization_id, currency, start, end),
        ).result_rows[0]
        at_risk = self.client.query(
            f"""SELECT coalesce(sumIf(mrr, status = 'overdue'), 0)
                FROM (
                    SELECT
                        subscription_id,
                        argMax(status, tuple(occurred_at, state_priority, toString(event_id))) AS status,
                        sum(mrr_delta) AS mrr
                    FROM subscription_history
                    WHERE organization_id = {{organization_id:UInt64}}
                      AND currency = {{currency:String}}
                      AND occurred_at < {{end:DateTime64(6)}}
                    GROUP BY subscription_id
                )""",
            parameters=self._parameters(organization_id, currency, start, end),
        ).result_rows[0][0]
        daily = self.client.query(
            """SELECT date, successful_attempts, failed_attempts
               FROM payment_daily
               WHERE organization_id = {organization_id:UInt64}
                 AND currency = {currency:String}
                 AND date >= toDate({start:DateTime64(6)})
                 AND date < toDate({end:DateTime64(6)})
               ORDER BY date""",
            parameters=self._parameters(organization_id, currency, start, end),
        ).result_rows
        declines = self.client.query(
            """SELECT decline_reason, count()
               FROM billing_events_dedup
               WHERE organization_id = {organization_id:UInt64}
                 AND currency = {currency:String}
                 AND event_type = 'payment.failed'
                 AND occurred_at >= {start:DateTime64(6)}
                 AND occurred_at < {end:DateTime64(6)}
               GROUP BY decline_reason
               ORDER BY decline_reason""",
            parameters=self._parameters(organization_id, currency, start, end),
        ).result_rows
        attempts = self.client.query(
            """SELECT attempts_to_success, count()
               FROM billing_events_dedup
               WHERE organization_id = {organization_id:UInt64}
                 AND currency = {currency:String}
                 AND event_type = 'invoice.paid'
                 AND occurred_at >= {start:DateTime64(6)}
                 AND occurred_at < {end:DateTime64(6)}
               GROUP BY attempts_to_success
               ORDER BY attempts_to_success""",
            parameters=self._parameters(organization_id, currency, start, end),
        ).result_rows
        return {
            "successful_attempts": int(successful), "failed_attempts": int(failed),
            "success_rate": successful / (successful + failed) if successful + failed else 0,
            "recovered_amount": metrics.amount(recovered_amount),
            "recovery_rate": recovered / cohort if cohort else 0,
            "at_risk_mrr": metrics.amount(at_risk),
            "series": metrics.payment_series(daily, periods),
            "declines": [{"reason": reason, "count": int(count)} for reason, count in declines],
            "attempts_to_success": [{"attempts": int(value), "count": int(count)} for value, count in attempts],
        }

    def plans(self, organization_id, currency, start, end):
        return [
            {"plan_id": int(plan_id), "revenue": metrics.amount(revenue), "subscribers": int(subscribers), "mrr": metrics.amount(mrr)}
            for plan_id, revenue, subscribers, mrr in self.client.query(
                f"""WITH
                    plan_ids AS (
                        SELECT DISTINCT plan_id
                        FROM billing_events_dedup
                        WHERE organization_id = {{organization_id:UInt64}}
                          AND currency = {{currency:String}}
                          AND plan_id > 0
                          AND occurred_at < {{end:DateTime64(6)}}
                    ),
                    revenue AS (
                        SELECT plan_id, sum(amount) AS revenue
                        FROM billing_events_dedup
                        WHERE organization_id = {{organization_id:UInt64}}
                          AND currency = {{currency:String}}
                          AND event_type = 'payment.succeeded'
                          AND occurred_at >= {{start:DateTime64(6)}}
                          AND occurred_at < {{end:DateTime64(6)}}
                        GROUP BY plan_id
                    ),
                    current AS (
                        SELECT
                            plan_id,
                            countIf(status IN {RECURRING}) AS subscribers,
                            sumIf(mrr, status IN {RECURRING}) AS mrr
                        FROM (
                            SELECT
                                subscription_id,
                                argMax(plan_id, tuple(occurred_at, state_priority, toString(event_id))) AS plan_id,
                                argMax(status, tuple(occurred_at, state_priority, toString(event_id))) AS status,
                                sum(mrr_delta) AS mrr
                            FROM subscription_history
                            WHERE organization_id = {{organization_id:UInt64}}
                              AND currency = {{currency:String}}
                              AND occurred_at < {{end:DateTime64(6)}}
                            GROUP BY subscription_id
                        )
                        GROUP BY plan_id
                    )
                    SELECT
                        plan_ids.plan_id,
                        coalesce(revenue.revenue, 0),
                        coalesce(current.subscribers, 0),
                        coalesce(current.mrr, 0)
                    FROM plan_ids
                    LEFT JOIN revenue USING plan_id
                    LEFT JOIN current USING plan_id
                    ORDER BY plan_id""",
                parameters=self._parameters(organization_id, currency, start, end),
            ).result_rows
        ]

    def cohorts(self, organization_id, currency, start, end):
        cohorts = self.client.query(
            """SELECT toStartOfMonth(occurred_at) AS cohort, uniqExact(subscription_id) AS size
               FROM subscription_history
               WHERE organization_id = {organization_id:UInt64}
                 AND currency = {currency:String}
                 AND event_type = 'subscription.created'
                 AND occurred_at >= {start:DateTime64(6)}
                 AND occurred_at < {end:DateTime64(6)}
               GROUP BY cohort
               ORDER BY cohort""",
            parameters=self._parameters(organization_id, currency, start, end),
        ).result_rows
        if not cohorts:
            return []
        first = cohorts[0][0]
        if not isinstance(first, datetime):
            first = datetime.combine(first, datetime.min.time(), tzinfo=timezone.utc)
        elif first.tzinfo is None:
            first = first.replace(tzinfo=timezone.utc)
        width = max(1, (end.year - first.year) * 12 + end.month - first.month)
        result = []
        for cohort, size in cohorts:
            if not isinstance(cohort, datetime):
                cohort = datetime.combine(cohort, datetime.min.time(), tzinfo=timezone.utc)
            elif cohort.tzinfo is None:
                cohort = cohort.replace(tzinfo=timezone.utc)
            cells = []
            for index in range(width):
                month = cohort.month + index + 1
                boundary = cohort.replace(year=cohort.year + (month - 1) // 12, month=(month - 1) % 12 + 1)
                if boundary > end:
                    cells.append({"month": index, "retained": None, "rate": None})
                    continue
                retained = self.client.query(
                    f"""SELECT countIf(status IN {RECURRING})
                        FROM (
                            SELECT
                                subscription_id,
                                argMax(status, tuple(occurred_at, state_priority, toString(event_id))) AS status
                            FROM subscription_history
                            WHERE organization_id = {{organization_id:UInt64}}
                              AND currency = {{currency:String}}
                              AND subscription_id IN (
                                  SELECT subscription_id
                                  FROM subscription_history
                                  WHERE organization_id = {{organization_id:UInt64}}
                                    AND currency = {{currency:String}}
                                    AND event_type = 'subscription.created'
                                    AND occurred_at >= {{cohort:DateTime64(6)}}
                                    AND occurred_at < {{cohort_end:DateTime64(6)}}
                                    AND occurred_at >= {{start:DateTime64(6)}}
                                    AND occurred_at < {{end:DateTime64(6)}}
                              )
                              AND occurred_at < {{boundary:DateTime64(6)}}
                            GROUP BY subscription_id
                        )""",
                    parameters={
                        "organization_id": organization_id, "currency": currency,
                        "cohort": cohort,
                        "cohort_end": cohort.replace(
                            year=cohort.year + cohort.month // 12,
                            month=cohort.month % 12 + 1,
                        ),
                        "start": start,
                        "end": end,
                        "boundary": boundary,
                    },
                ).result_rows[0][0]
                cells.append({"month": index, "retained": int(retained), "rate": retained / size if size else 0})
            result.append({"cohort": cohort.strftime("%Y-%m"), "size": int(size), "cells": cells})
        return result
