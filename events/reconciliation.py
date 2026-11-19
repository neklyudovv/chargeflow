import base64
import json
import logging
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from django.conf import settings

from events.models import AnalyticsFact
from events.replay import replay_facts

logger = logging.getLogger(__name__)


def clickhouse_query(query, parameters):
    if not settings.CLICKHOUSE_URL:
        raise ValueError("CLICKHOUSE_URL must be configured")
    request_parameters = {"database": settings.CLICKHOUSE_DATABASE, **parameters}
    request = Request(
        f"{settings.CLICKHOUSE_URL.rstrip('/')}/?{urlencode(request_parameters)}",
        data=query.encode(),
        method="POST",
        headers={"Content-Type": "text/plain; charset=utf-8"},
    )
    if settings.CLICKHOUSE_READ_USERNAME or settings.CLICKHOUSE_READ_PASSWORD:
        credentials = f"{settings.CLICKHOUSE_READ_USERNAME}:{settings.CLICKHOUSE_READ_PASSWORD}".encode()
        request.add_header("Authorization", f"Basic {base64.b64encode(credentials).decode()}")
    with urlopen(request, timeout=settings.CLICKHOUSE_HTTP_TIMEOUT_SECONDS) as response:
        return [json.loads(line) for line in response.read().decode().splitlines() if line]


def reconcile_analytics(since=None):
    if not settings.REDIS_EVENTS_URL:
        raise ValueError("REDIS_EVENTS_URL must be configured")
    facts = AnalyticsFact.objects.order_by("organization_id", "occurred_at", "id")
    if since is not None:
        facts = facts.filter(occurred_at__gte=since)

    current_day = None
    ledger_totals = {}
    checked_groups = 0

    def compare_day(key, totals):
        organization_id, day = key
        start = datetime.combine(day, time.min, tzinfo=timezone.utc)
        end = start + timedelta(days=1)
        for currency, (count, amount) in sorted(totals.items()):
            rows = clickhouse_query(
                """SELECT count() AS event_count,
toString(sumIf(amount, event_type = 'payment.succeeded')) AS payment_amount
FROM billing_events FINAL
WHERE organization_id = {organization_id:UInt64}
  AND occurred_at >= {start:DateTime64(3)}
  AND occurred_at < {end:DateTime64(3)}
  AND toStringCutToZero(currency) = {currency:String}
FORMAT JSONEachRow""",
                {
                    "param_organization_id": organization_id,
                    "param_start": start.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
                    "param_end": end.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
                    "param_currency": currency,
                },
            )
            read_count = int(rows[0]["event_count"]) if rows else 0
            read_amount = Decimal(rows[0].get("payment_amount") or "0") if rows else Decimal("0")
            if read_count != count or read_amount != amount:
                logger.warning(
                    "analytics drift organization=%s day=%s currency=%s ledger_count=%s clickhouse_count=%s ledger_payment_amount=%s clickhouse_payment_amount=%s",
                    organization_id, day, currency, count, read_count, amount, read_amount,
                )

    for fact in facts.iterator(chunk_size=500):
        day = (fact.organization_id, fact.occurred_at.date())
        if current_day is not None and day != current_day:
            compare_day(current_day, ledger_totals)
            checked_groups += len(ledger_totals)
            ledger_totals = {}
        current_day = day
        payload = fact.payload if isinstance(fact.payload, dict) else {}
        currency = str(payload.get("currency") or "")
        total = ledger_totals.setdefault(currency, [0, Decimal("0")])
        total[0] += 1
        if fact.event_type == "payment.succeeded":
            try:
                total[1] += Decimal(str(payload.get("amount", "0")))
            except (InvalidOperation, TypeError, ValueError):
                logger.warning("analytics ledger has invalid amount event_id=%s", fact.event_id)

    if current_day is not None:
        compare_day(current_day, ledger_totals)
        checked_groups += len(ledger_totals)

    repaired = 0
    facts_by_id = AnalyticsFact.objects.order_by("id")
    if since is not None:
        facts_by_id = facts_by_id.filter(occurred_at__gte=since)
    batch = []
    for fact in facts_by_id.iterator(chunk_size=500):
        batch.append(fact)
        if len(batch) < 500:
            continue
        repaired += _repair_batch(batch)
        batch.clear()
    if batch:
        repaired += _repair_batch(batch)
    return checked_groups, repaired


def _repair_batch(facts):
    placeholders = ",".join(f"{{event_id_{index}:UUID}}" for index in range(len(facts)))
    rows = clickhouse_query(
        f"""SELECT toString(event_id) AS event_id, event_type, schema_version,
organization_id, toString(occurred_at) AS occurred_at, payload,
customer_id AS projected_customer_id,
subscription_id AS projected_subscription_id,
plan_id AS projected_plan_id, invoice_id AS projected_invoice_id,
payment_attempt_id AS projected_payment_attempt_id,
toString(amount) AS projected_amount,
toStringCutToZero(currency) AS projected_currency,
toString(mrr_delta) AS projected_mrr_delta,
movement_type AS projected_movement_type, status AS projected_status,
is_recovery AS projected_is_recovery,
decline_reason AS projected_decline_reason,
attempts_to_success AS projected_attempts_to_success,
canceled_reason AS projected_canceled_reason
FROM billing_events FINAL
WHERE billing_events.event_id IN ({placeholders})
FORMAT JSONEachRow""",
        {f"param_event_id_{index}": str(fact.event_id) for index, fact in enumerate(facts)},
    )
    found = {row["event_id"]: row for row in rows}
    repair = []
    for fact in facts:
        row = found.get(str(fact.event_id))
        source_payload = fact.payload if isinstance(fact.payload, dict) else {}
        payload = row.get("payload") if row else None
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except json.JSONDecodeError:
                payload = None
        occurred_at = row.get("occurred_at", "") if row else ""
        if occurred_at:
            try:
                occurred_at = datetime.fromisoformat(str(occurred_at).replace("Z", "+00:00"))
                if occurred_at.tzinfo is None:
                    occurred_at = occurred_at.replace(tzinfo=timezone.utc)
                occurred_at = occurred_at.astimezone(timezone.utc)
            except ValueError:
                occurred_at = ""
        projection_mismatch = False
        if row is not None:
            for field in ("customer_id", "subscription_id", "plan_id", "invoice_id", "payment_attempt_id"):
                result_field = f"projected_{field}" if f"projected_{field}" in row else field
                if result_field in row:
                    try:
                        expected = int(source_payload.get(field) or 0)
                        actual = int(row[result_field])
                    except (TypeError, ValueError):
                        projection_mismatch = True
                    else:
                        projection_mismatch |= actual != expected
            decimal_sources = {
                "amount": source_payload.get("amount", source_payload.get("total", "0")),
                "mrr_delta": source_payload.get("mrr_delta", "0"),
            }
            for field, source in decimal_sources.items():
                result_field = f"projected_{field}" if f"projected_{field}" in row else field
                if result_field in row:
                    try:
                        projection_mismatch |= Decimal(str(row[result_field])) != Decimal(str(source))
                    except (InvalidOperation, TypeError, ValueError):
                        projection_mismatch = True
            string_sources = {
                "currency": source_payload.get("currency") or "",
                "movement_type": source_payload.get("movement_type") or "none",
                "status": source_payload.get("status") or "",
                "decline_reason": (
                    source_payload.get("provider_response", {}).get("status", "")
                    if isinstance(source_payload.get("provider_response", {}), dict)
                    else ""
                ),
                "canceled_reason": source_payload.get("canceled_reason") or "",
            }
            for field, source in string_sources.items():
                result_field = f"projected_{field}" if f"projected_{field}" in row else field
                if result_field in row:
                    projection_mismatch |= str(row[result_field]) != str(source)
            integer_sources = {
                "is_recovery": int(source_payload.get("is_recovery", False)),
                "attempts_to_success": source_payload.get("attempts_to_success", 0),
            }
            for field, source in integer_sources.items():
                result_field = f"projected_{field}" if f"projected_{field}" in row else field
                if result_field in row:
                    try:
                        projection_mismatch |= int(row[result_field]) != int(source)
                    except (TypeError, ValueError):
                        projection_mismatch = True
        if (
            row is None
            or row.get("event_type") != fact.event_type
            or str(row.get("schema_version", "")) != str(fact.schema_version)
            or str(row.get("organization_id", "")) != str(fact.organization_id)
            or not occurred_at
            or occurred_at != fact.occurred_at.astimezone(timezone.utc)
            or payload != fact.payload
            or projection_mismatch
        ):
            repair.append(fact)
    if repair:
        replay_facts(repair, settings.REDIS_EVENTS_URL)
    return len(repair)
