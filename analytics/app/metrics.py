from collections import Counter, defaultdict
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal


ZERO = Decimal("0")
STATE_PRIORITY = {
    "subscription.created": 0,
    "subscription.renewed": 1,
    "subscription.activated": 2,
    "subscription.overdue": 3,
    "subscription.canceled": 4,
}


def amount(value):
    return format(Decimal(value), "f")


def boundaries(start, end, interval):
    values = []
    current = start
    while current < end:
        if interval == "day":
            following = current + timedelta(days=1)
        elif interval == "week":
            following = current + timedelta(days=7)
        else:
            month = current.month + 1
            following = current.replace(year=current.year + month // 13, month=(month - 1) % 12 + 1, day=1)
        values.append((current, min(following, end)))
        current = following
    return values


def _ordered(facts):
    return sorted(facts, key=lambda row: (row["occurred_at"], STATE_PRIORITY.get(row["event_type"], 0), row["event_id"]))


def states_at(facts, cutoff):
    states = {}
    mrr = defaultdict(Decimal)
    for row in _ordered(facts):
        if row["occurred_at"] >= cutoff or not row["event_type"].startswith("subscription."):
            continue
        subscription_id = row["subscription_id"]
        mrr[subscription_id] += row["mrr_delta"]
        states[subscription_id] = {
            "status": row["status"],
            "customer_id": row["customer_id"],
            "plan_id": row["plan_id"],
            "mrr": mrr[subscription_id],
            "payload": row["payload"],
        }
    return states


def _mrr(states):
    return sum((state["mrr"] for state in states.values() if state["status"] in {"active", "overdue"}), ZERO)


def _recurring(states):
    return [state for state in states.values() if state["status"] in {"active", "overdue"}]


def overview(facts, start, end):
    states = states_at(facts, end)
    recurring = _recurring(states)
    total_mrr = _mrr(states)
    customers = {state["customer_id"] for state in recurring}
    churn_start = max(start, end - timedelta(days=30))
    churn = churn_metrics(facts, churn_start, end)
    return {
        "mrr": amount(total_mrr),
        "collected": amount(sum((row["amount"] for row in facts if row["event_type"] == "payment.succeeded" and start <= row["occurred_at"] < end), ZERO)),
        "active_subscriptions": sum(state["status"] == "active" for state in states.values()),
        "trials": sum(state["status"] == "trial" for state in states.values()),
        "arpu": amount(total_mrr / len(customers) if customers else ZERO),
        "sparkline": [{"date": left.date().isoformat(), "mrr": amount(_mrr(states_at(facts, right)))} for left, right in boundaries(start, end, "day")],
        "churn_rate_30d": churn["logo_churn"],
    }


def revenue(facts, start, end, interval):
    cumulative = ZERO
    data = []
    for left, right in boundaries(start, end, interval):
        value = sum((row["amount"] for row in facts if row["event_type"] == "payment.succeeded" and left <= row["occurred_at"] < right), ZERO)
        cumulative += value
        data.append({"date": left.date().isoformat(), "amount": amount(value), "cumulative": amount(cumulative)})
    return data


def movement(facts, start, end, interval):
    def totals(left, right):
        result = {"new": ZERO, "churn": ZERO, "reactivation": ZERO}
        for row in facts:
            movement_type = row["movement_type"]
            if left <= row["occurred_at"] < right and movement_type in result:
                result[movement_type] += row["mrr_delta"]
        return result
    total = totals(start, end)
    return {
        **{key: amount(value) for key, value in total.items()},
        "series": [{"date": left.date().isoformat(), **{key: amount(value) for key, value in totals(left, right).items()}} for left, right in boundaries(start, end, interval)],
    }


def subscriptions(facts, start, end, interval):
    data = []
    for left, right in boundaries(start, end, interval):
        states = states_at(facts, right)
        counts = Counter(state["status"] for state in states.values())
        data.append({
            "date": left.date().isoformat(),
            "active": counts["active"], "trial": counts["trial"], "overdue": counts["overdue"], "canceled": counts["canceled"],
            "new": sum(row["event_type"] == "subscription.created" and left <= row["occurred_at"] < right for row in facts),
            "canceled_count": sum(row["event_type"] == "subscription.canceled" and left <= row["occurred_at"] < right for row in facts),
        })
    return data


def funnel(facts, start, end):
    trials = {}
    converted = set()
    for row in _ordered(facts):
        if row["occurred_at"] >= end:
            continue
        if row["event_type"] == "subscription.created" and row["status"] == "trial" and start <= row["occurred_at"]:
            trials[row["subscription_id"]] = row["occurred_at"]
        elif row["event_type"] == "subscription.activated" and row["subscription_id"] in trials and row["occurred_at"] >= trials[row["subscription_id"]]:
            converted.add(row["subscription_id"])
    count = len(trials)
    return {"trials": count, "converted": len(converted), "conversion_rate": len(converted) / count if count else 0}


def churn_metrics(facts, start, end):
    opening = states_at(facts, start)
    recurring = _recurring(opening)
    opening_customers = {state["customer_id"] for state in recurring}
    opening_subscriptions = {subscription_id for subscription_id, state in opening.items() if state["status"] in {"active", "overdue"}}
    opening_mrr = _mrr(opening)
    lost_customers = set()
    voluntary = non_payment = 0
    for row in _ordered(facts):
        if not start <= row["occurred_at"] < end or row["event_type"] != "subscription.canceled":
            continue
        if row["payload"].get("canceled_reason") == "voluntary":
            voluntary += 1
        elif row["payload"].get("canceled_reason") == "non_payment":
            non_payment += 1
        customer_id = row["customer_id"]
        before = states_at(facts, row["occurred_at"])
        after = states_at(facts, row["occurred_at"] + timedelta(microseconds=1))
        if any(state["customer_id"] == customer_id for state in _recurring(before)) and not any(state["customer_id"] == customer_id for state in _recurring(after)):
            lost_customers.add(customer_id)
    lost_mrr = -sum((row["mrr_delta"] for row in facts if row["event_type"] == "subscription.canceled" and row["subscription_id"] in opening_subscriptions and start <= row["occurred_at"] < end), ZERO)
    return {
        "logo_churn": len(lost_customers & opening_customers) / len(opening_customers) if opening_customers else 0,
        "revenue_churn": float(lost_mrr / opening_mrr) if opening_mrr else 0,
        "opening_customers": len(opening_customers), "opening_mrr": amount(opening_mrr),
        "voluntary_cancellations": voluntary, "non_payment_cancellations": non_payment,
    }


def payment_health(facts, start, end, interval):
    attempts = [row for row in facts if row["event_type"] in {"payment.succeeded", "payment.failed"} and start <= row["occurred_at"] < end]
    successful = sum(row["event_type"] == "payment.succeeded" for row in attempts)
    failed = sum(row["event_type"] == "payment.failed" for row in attempts)
    failed_invoices = {row["invoice_id"] for row in attempts if row["event_type"] == "payment.failed"}
    recovered = {row["invoice_id"] for row in attempts if row["event_type"] == "payment.succeeded" and row["payload"].get("is_recovery") and row["invoice_id"] in failed_invoices}
    def series(left, right):
        success = sum(row["event_type"] == "payment.succeeded" and left <= row["occurred_at"] < right for row in attempts)
        failure = sum(row["event_type"] == "payment.failed" and left <= row["occurred_at"] < right for row in attempts)
        return {"date": left.date().isoformat(), "successful_attempts": success, "failed_attempts": failure, "success_rate": success / (success + failure) if success + failure else 0}
    declines = Counter(row["payload"].get("provider_response", {}).get("status", "unknown") for row in attempts if row["event_type"] == "payment.failed")
    attempts_to_success = Counter(int(row["payload"].get("attempts_to_success", 0)) for row in facts if row["event_type"] == "invoice.paid" and start <= row["occurred_at"] < end)
    states = states_at(facts, end)
    return {
        "successful_attempts": successful, "failed_attempts": failed,
        "success_rate": successful / (successful + failed) if successful + failed else 0,
        "recovered_amount": amount(sum((row["amount"] for row in attempts if row["invoice_id"] in recovered and row["event_type"] == "payment.succeeded"), ZERO)),
        "recovery_rate": len(recovered) / len(failed_invoices) if failed_invoices else 0,
        "at_risk_mrr": amount(sum((state["mrr"] for state in states.values() if state["status"] == "overdue"), ZERO)),
        "series": [series(left, right) for left, right in boundaries(start, end, interval)],
        "declines": [{"reason": reason, "count": count} for reason, count in sorted(declines.items())],
        "attempts_to_success": [{"attempts": attempts, "count": count} for attempts, count in sorted(attempts_to_success.items())],
    }


def plans(facts, start, end):
    current = states_at(facts, end)
    plan_ids = {row["plan_id"] for row in facts if row["plan_id"] and row["occurred_at"] < end}
    result = []
    for plan_id in sorted(plan_ids):
        subscribers = [state for state in current.values() if state["plan_id"] == plan_id and state["status"] in {"active", "overdue"}]
        result.append({
            "plan_id": plan_id,
            "revenue": amount(sum((row["amount"] for row in facts if row["event_type"] == "payment.succeeded" and row["plan_id"] == plan_id and start <= row["occurred_at"] < end), ZERO)),
            "subscribers": len(subscribers), "mrr": amount(sum((state["mrr"] for state in subscribers), ZERO)),
        })
    return result


def cohorts(facts, start, end):
    created = [row for row in facts if row["event_type"] == "subscription.created" and start <= row["occurred_at"] < end]
    grouped = defaultdict(list)
    for row in created:
        grouped[row["occurred_at"].strftime("%Y-%m")].append(row)
    result = []
    if not grouped:
        return result
    first_cohort = min(grouped)
    first_year, first_month = map(int, first_cohort.split("-"))
    width = max(1, (end.year - first_year) * 12 + end.month - first_month)
    for cohort, rows in sorted(grouped.items()):
        year, month = map(int, cohort.split("-"))
        cells = []
        index = 0
        while index < width:
            boundary_month = month + index + 1
            boundary = datetime(year + (boundary_month - 1) // 12, (boundary_month - 1) % 12 + 1, 1, tzinfo=timezone.utc)
            if boundary > end:
                cells.append({"month": index, "retained": None, "rate": None})
            else:
                states = states_at(facts, boundary)
                retained = sum(states.get(row["subscription_id"], {}).get("status") in {"active", "overdue"} for row in rows)
                cells.append({"month": index, "retained": retained, "rate": retained / len(rows) if rows else 0})
            index += 1
        result.append({"cohort": cohort, "size": len(rows), "cells": cells})
    return result
