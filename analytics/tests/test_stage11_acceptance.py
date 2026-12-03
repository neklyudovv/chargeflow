import json
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import pytest

ROUTES = ["overview", "revenue/timeseries", "mrr/movement", "subscriptions/timeseries", "subscriptions/funnel", "churn", "payments/health", "plans/breakdown", "cohorts/retention"]


def fact(kind, day, org=11, **payload):
    base = {"subscription_id": 1, "customer_id": 1, "plan_id": 1, "currency": "USD", "status": "active"}
    if kind.startswith("subscription."):
        base.update(started_at="2026-01-01T00:00:00+00:00", current_period_start="2026-01-01T00:00:00+00:00", current_period_end="2026-03-01T00:00:00+00:00", mrr_delta="0", movement_type="none")
    elif kind.startswith("invoice."):
        base.update(invoice_id=1, total="12.50", period_start="2026-01-01T00:00:00+00:00", period_end="2026-02-01T00:00:00+00:00")
    else:
        base.update(invoice_id=1, payment_attempt_id=1, amount="12.50", provider="mock")
    base.update(payload)
    return {"event_id": str(uuid4()), "event_type": kind, "schema_version": 1, "organization_id": org, "occurred_at": f"2026-{day}T00:00:00+00:00", "payload": base}


@pytest.fixture
def stack(monkeypatch):
    from analytics.app.config import Settings
    from analytics.app.store import ClickHouseStore
    from analytics.app.api import create_app
    from fastapi.testclient import TestClient
    from redis import Redis

    monkeypatch.setenv("CLICKHOUSE_DATABASE", "stage11_test_" + uuid4().hex[:12])
    monkeypatch.setenv("ANALYTICS_JWT_SECRET", "synthetic-stage11-signing-key-with-32-bytes")
    monkeypatch.setenv("ANALYTICS_THROTTLE_PER_MINUTE", "1000")
    settings = Settings()
    store = ClickHouseStore(settings)
    store.migrate()
    redis = Redis.from_url(os.environ["REDIS_EVENTS_URL"], decode_responses=True)
    redis.delete("chargeflow:events", "chargeflow:events:dlq")
    client = TestClient(create_app(settings=settings, store=store, redis_client=redis))
    yield store, redis, client, settings
    redis.delete("chargeflow:events", "chargeflow:events:dlq")
    store.client.command(f"DROP DATABASE `{settings.clickhouse_database}`")
    store.close()
    redis.close()


def auth(org=11, **changes):
    import jwt

    now = datetime.now(timezone.utc)
    claims = {"org_id": org, "sub": "fixture", "role": "read", "aud": "analytics", "iat": now, "exp": now + timedelta(minutes=10), **changes}
    token = jwt.encode(claims, "synthetic-stage11-signing-key-with-32-bytes", algorithm="HS256")
    return {"Authorization": f"Bearer {token}"}


def seed(store):
    rows = [
        fact("subscription.created", "01-01", mrr_delta="12.50", movement_type="new"),
        fact("subscription.created", "01-02", subscription_id=2, customer_id=2, status="trial", mrr_delta="0"),
        fact("subscription.activated", "01-03", subscription_id=2, customer_id=2, mrr_delta="20", movement_type="new"),
        fact("payment.failed", "01-04", status="failed", provider_response={"status": "declined"}),
        fact("invoice.failed", "01-04", status="failed", dunning_attempt=0),
        fact("subscription.overdue", "01-04", status="overdue", at_risk_mrr="12.50"),
        fact("payment.succeeded", "01-05", payment_attempt_id=2, status="success", is_recovery=True),
        fact("invoice.paid", "01-05", status="paid", attempts_to_success=2),
        fact("subscription.activated", "01-05", movement_type="reactivation"),
        fact("subscription.canceled", "01-10", subscription_id=2, customer_id=2, status="canceled", canceled_at="2026-01-10T00:00:00+00:00", canceled_reason="voluntary", mrr_delta="-20", movement_type="churn"),
        fact("subscription.created", "01-01", org=22, mrr_delta="999", movement_type="new"),
        fact("subscription.created", "01-01", subscription_id=3, customer_id=3, currency="EUR", mrr_delta="777", movement_type="new"),
        fact("payment.succeeded", "01-06", org=22, amount="999", status="success", is_recovery=False),
        fact("payment.succeeded", "01-06", currency="EUR", amount="777", payment_attempt_id=3, status="success", is_recovery=False),
    ]
    store.insert_events(list(reversed(rows)))
    store.insert_events(rows)
    return rows


@pytest.mark.parametrize("route", ROUTES)
def test_every_endpoint_is_authenticated_scoped_and_exportable(stack, route):
    store, _, client, _ = stack
    seed(store)
    query = {"from": "2026-01-01", "to": "2026-02-01", "currency": "USD"}
    url = "/v1/" + route
    assert client.get(url, params=query).status_code == 401
    response = client.get(url, params=query, headers=auth())
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["currency"] == "USD" and body["data"] is not None
    assert "999" not in response.text and "777" not in response.text
    exported = client.get(url, params=query | {"format": "csv"}, headers=auth())
    assert exported.status_code == 200 and "text/csv" in exported.headers["content-type"]
    assert "999" not in exported.text and "777" not in exported.text
    for bad in ({"org_id": "22"}, {"from": "2026-02-01", "to": "2026-01-01"}, {"currency": "usd"}, {"interval": "invalid"}):
        assert client.get(url, params=query | bad, headers=auth()).status_code == 422
    assert client.get(url, params=query, headers=auth(exp=datetime.now(timezone.utc) - timedelta(seconds=1))).status_code == 401
    assert client.get(url, params=query, headers=auth(aud="billing")).status_code == 401


def test_known_metrics_survive_duplicates_and_out_of_order_delivery(stack):
    store, _, client, _ = stack
    seed(store)
    def data(route):
        response = client.get("/v1/" + route, params={"from": "2026-01-01", "to": "2026-02-01", "currency": "USD"}, headers=auth())
        assert response.status_code == 200, response.text
        return response.json()["data"]
    overview = data("overview")
    assert Decimal(str(overview["mrr"])) == Decimal("12.50")
    assert Decimal(str(overview["collected"])) == Decimal("12.50")
    assert overview["active_subscriptions"] == 1 and overview["trials"] == 0
    assert Decimal(str(overview["arpu"])) == Decimal("12.50")
    funnel = data("subscriptions/funnel")
    assert (funnel["trials"], funnel["converted"]) == (1, 1)
    health = data("payments/health")
    assert health["successful_attempts"] == 1 and health["failed_attempts"] == 1
    assert Decimal(str(health["recovered_amount"])) == Decimal("12.50")
    assert health["recovery_rate"] == 1
    movement = data("mrr/movement")
    assert Decimal(str(movement["new"])) == Decimal("32.50")
    assert Decimal(str(movement["churn"])) == Decimal("-20")
    assert Decimal(str(movement["reactivation"])) == 0
    assert data("churn")["voluntary_cancellations"] == 1
    assert data("churn")["non_payment_cancellations"] == 0
    assert data("plans/breakdown")[0]["subscribers"] == 1
    assert data("cohorts/retention")[0]["size"] == 2
    revenue = data("revenue/timeseries")
    assert sum(Decimal(str(row["amount"])) for row in revenue) == Decimal("12.50")
    assert data("subscriptions/timeseries")[-1]["active"] == 1


def test_consumer_replays_after_ack_failure_and_does_not_preclaim_on_insert_failure(stack, monkeypatch):
    from analytics.app.consumer import Consumer

    store, redis, _, _ = stack
    consumer = Consumer(redis, store, consumer_name="locked-fixture")
    event = fact("payment.succeeded", "01-05", status="success", is_recovery=False)
    fields = {key: json.dumps(value) if key == "payload" else str(value) for key, value in event.items()}
    redis.xadd("chargeflow:events", fields)
    original = store.insert_events
    monkeypatch.setattr(store, "insert_events", lambda events: (_ for _ in ()).throw(RuntimeError("insert unavailable")))
    with pytest.raises(RuntimeError, match="insert unavailable"):
        consumer.run_once(block_ms=1)
    assert redis.xpending("chargeflow:events", "analytics")["pending"] == 1
    monkeypatch.setattr(store, "insert_events", original)
    messages = redis.xreadgroup("analytics", "locked-fixture", {"chargeflow:events": "0"}, count=500)[0][1]
    consumer.process_messages(messages)
    redis.xadd("chargeflow:events", fields)
    consumer.run_once(block_ms=1)
    assert redis.xpending("chargeflow:events", "analytics")["pending"] == 0
    result = store.client.query("SELECT count() FROM billing_events FINAL").result_rows[0][0]
    assert result == 1
