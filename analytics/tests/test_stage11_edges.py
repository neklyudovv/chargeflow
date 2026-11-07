import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
import clickhouse_connect
from clickhouse_connect.driver.exceptions import DatabaseError
from fastapi.testclient import TestClient
from redis import Redis
from redis.exceptions import RedisError

from analytics.app import metrics
from analytics.app.api import create_app
from analytics.app.config import Settings
from analytics.app.consumer import Consumer
from analytics.app.store import ClickHouseStore
from analytics.tests.test_stage11_acceptance import auth, fact, seed


@pytest.fixture
def analytics_stack(monkeypatch):
    database = "stage11_edge_" + uuid4().hex[:12]
    monkeypatch.setenv("CLICKHOUSE_DATABASE", database)
    monkeypatch.setenv("ANALYTICS_JWT_SECRET", "synthetic-stage11-signing-key-with-32-bytes")
    monkeypatch.setenv("ANALYTICS_THROTTLE_PER_MINUTE", "1000")
    settings = Settings()
    store = ClickHouseStore(settings)
    store.migrate()
    redis_client = Redis.from_url(settings.redis_events_url, decode_responses=True)
    redis_client.delete("chargeflow:events", "chargeflow:events:dlq")
    client = TestClient(create_app(settings=settings, store=store, redis_client=redis_client))
    yield store, redis_client, client, settings
    redis_client.delete("chargeflow:events", "chargeflow:events:dlq")
    store.client.command(f"DROP DATABASE IF EXISTS `{database}`", use_database=False)
    store.close()
    redis_client.close()


def test_full_metric_contract_and_boundary_openings(analytics_stack):
    store, _, client, _ = analytics_stack
    seed(store)
    query = {"from": "2026-01-01", "to": "2026-02-01", "currency": "USD"}
    def data(route, params=query):
        response = client.get("/v1/" + route, params=params, headers=auth())
        assert response.status_code == 200
        return response.json()["data"]
    overview = data("overview")
    assert len(overview["sparkline"]) == 31 and overview["churn_rate_30d"] == 0
    revenue = data("revenue/timeseries")
    assert revenue[-1]["cumulative"] == "12.5000"
    movement = data("mrr/movement")
    assert sum(Decimal(row["new"]) for row in movement["series"]) == Decimal("32.5000")
    subscription_rows = data("subscriptions/timeseries")
    assert subscription_rows[3]["overdue"] == 1 and subscription_rows[-1]["canceled"] == 1
    assert data("subscriptions/funnel")["conversion_rate"] == 1
    churn = data("churn")
    assert churn["opening_customers"] == 0 and churn["opening_mrr"] == "0" and churn["revenue_churn"] == 0
    health = data("payments/health")
    assert health["success_rate"] == 0.5 and health["declines"] == [{"reason": "declined", "count": 1}]
    assert health["attempts_to_success"] == [{"attempts": 2, "count": 1}] and health["at_risk_mrr"] == "0"
    plan = data("plans/breakdown")[0]
    assert plan == {"plan_id": 1, "revenue": "12.5000", "subscribers": 1, "mrr": "12.5000"}
    cohort = data("cohorts/retention")[0]
    assert cohort["cells"][0] == {"month": 0, "retained": 1, "rate": 0.5}
    partial = data("subscriptions/timeseries", query | {"from": "2026-01-04", "to": "2026-01-06"})
    assert partial[0]["date"] == "2026-01-04" and partial[0]["active"] == 1 and partial[0]["overdue"] == 1
    monthly = data("revenue/timeseries", query | {"from": "2026-01-02", "to": "2026-02-03", "interval": "month"})
    assert [row["date"] for row in monthly] == ["2026-01-02", "2026-02-01"]
    weekly = data("revenue/timeseries", query | {"from": "2025-12-29", "to": "2026-01-13", "interval": "week"})
    assert [row["date"] for row in weekly] == ["2025-12-29", "2026-01-05", "2026-01-12"]
    year_boundary = data("revenue/timeseries", query | {"from": "2025-12-15", "to": "2026-02-03", "interval": "month"})
    assert [row["date"] for row in year_boundary] == ["2025-12-15", "2026-01-01", "2026-02-01"]
    eur = data("overview", query | {"currency": "EUR"})
    assert Decimal(eur["mrr"]) == Decimal("777") and Decimal(eur["collected"]) == Decimal("777")
    empty = client.get("/v1/overview", params=query, headers=auth(org=99)).json()["data"]
    assert empty["mrr"] == "0" and empty["arpu"] == "0" and empty["active_subscriptions"] == 0

    opening = fact("subscription.created", "01-01", subscription_id=10, customer_id=10, mrr_delta="5", movement_type="new")
    opening["occurred_at"] = "2025-12-20T00:00:00+00:00"
    lost = fact("subscription.canceled", "01-15", subscription_id=10, customer_id=10, status="canceled", canceled_at="2026-01-15T00:00:00+00:00", canceled_reason="non_payment", mrr_delta="-5", movement_type="churn")
    store.insert_events([opening, lost])
    churn_with_opening = data("churn")
    assert churn_with_opening["opening_customers"] == 1 and Decimal(churn_with_opening["opening_mrr"]) == 5
    assert churn_with_opening["logo_churn"] == 1 and churn_with_opening["revenue_churn"] == 1


def test_timestamp_ties_and_concurrent_old_replay_are_stable(analytics_stack):
    store, _, _, settings = analytics_stack
    activated = fact("subscription.activated", "01-03", mrr_delta="10", movement_type="new")
    canceled = fact("subscription.canceled", "01-03", status="canceled", canceled_at="2026-01-03T00:00:00+00:00", canceled_reason="voluntary", mrr_delta="-10", movement_type="churn")
    def insert_replay(events):
        worker = ClickHouseStore(settings)
        try:
            worker.insert_events(events)
        finally:
            worker.close()
    with ThreadPoolExecutor(max_workers=4) as executor:
        list(executor.map(insert_replay, [[activated, canceled]] * 4))
    store.insert_events([activated, canceled])
    rows = store.client.query("SELECT count() FROM billing_events FINAL").result_rows[0][0]
    assert rows == 2
    facts = store.facts(11, "USD", datetime(2026, 2, 1, tzinfo=timezone.utc))
    assert metrics.states_at(list(reversed(facts)), datetime(2026, 2, 1, tzinfo=timezone.utc))[1]["status"] == "canceled"
    assert Decimal(metrics.overview(facts, datetime(2026, 1, 1, tzinfo=timezone.utc), datetime(2026, 2, 1, tzinfo=timezone.utc))["mrr"]) == 0


def test_poison_waits_for_budget_and_dlq_failure_stays_pending(analytics_stack, monkeypatch, caplog):
    store, redis_client, _, _ = analytics_stack
    consumer = Consumer(redis_client, store, consumer_name="poison-edge")
    fields = {
        "event_id": str(uuid4()), "event_type": "payment.failed", "schema_version": "1",
        "organization_id": "11", "occurred_at": "2026-01-01T00:00:00+00:00",
        "payload": json.dumps({"private": "must-not-be-logged"}),
    }
    message_id = redis_client.xadd("chargeflow:events", fields)
    messages = redis_client.xreadgroup("analytics", "poison-edge", {"chargeflow:events": ">"}, count=1)[0][1]
    consumer.process_messages(messages)
    assert redis_client.xpending("chargeflow:events", "analytics")["pending"] == 1
    for _ in range(5):
        consumer.process_messages(redis_client.xclaim("chargeflow:events", "analytics", "poison-edge", 0, [message_id]))
    assert redis_client.xpending("chargeflow:events", "analytics")["pending"] == 0
    assert redis_client.xlen("chargeflow:events:dlq") == 1
    assert "must-not-be-logged" not in caplog.text

    second_id = redis_client.xadd("chargeflow:events", fields)
    redis_client.xreadgroup("analytics", "poison-edge", {"chargeflow:events": ">"}, count=1)
    for _ in range(5):
        redis_client.xclaim("chargeflow:events", "analytics", "poison-edge", 0, [second_id])
    class BrokenPipeline:
        def xadd(self, *args, **kwargs):
            return self
        def xack(self, *args, **kwargs):
            return self
        def execute(self):
            raise RedisError("synthetic DLQ outage")
    monkeypatch.setattr(redis_client, "pipeline", lambda transaction=True: BrokenPipeline())
    with pytest.raises(RedisError, match="synthetic DLQ outage"):
        consumer.process_messages(redis_client.xclaim("chargeflow:events", "analytics", "poison-edge", 0, [second_id]))
    assert redis_client.xpending("chargeflow:events", "analytics")["pending"] == 1


def test_wrong_claims_and_limiter_failure_fail_closed(analytics_stack, monkeypatch):
    _, redis_client, client, _ = analytics_stack
    query = {"from": "2026-01-01", "to": "2026-02-01", "currency": "USD"}
    assert client.get("/v1/overview", params=query, headers=auth(role="write")).status_code == 401
    assert client.get("/v1/overview", params=query, headers=auth(sub="")).status_code == 401
    monkeypatch.setattr(redis_client, "eval", lambda *args: (_ for _ in ()).throw(RedisError("synthetic limiter outage")))
    response = client.get("/v1/overview", params=query, headers=auth())
    assert response.status_code == 503 and "synthetic" not in response.text


def test_read_principal_has_server_side_write_and_read_limits(monkeypatch):
    suffix = uuid4().hex[:12]
    database = "stage11_quota_" + suffix
    username = "stage11_reader_" + suffix
    monkeypatch.setenv("CLICKHOUSE_DATABASE", database)
    monkeypatch.setenv("CLICKHOUSE_READ_USERNAME", username)
    monkeypatch.setenv("CLICKHOUSE_READ_PASSWORD", "synthetic-read-password-with-32-bytes")
    monkeypatch.setenv("ANALYTICS_QUERY_MAX_ROWS_TO_READ", "1")
    settings = Settings()
    writer = ClickHouseStore(settings)
    try:
        writer.migrate()
        writer.insert_events([fact("subscription.created", "01-01", subscription_id=index, customer_id=index) for index in (1, 2)])
        reader = clickhouse_connect.get_client(
            host="127.0.0.1", port=58123, username=username,
            password=settings.clickhouse_read_password, database=database,
        )
        try:
            with pytest.raises(DatabaseError):
                reader.command("TRUNCATE TABLE billing_events")
            with pytest.raises(DatabaseError):
                reader.query("SELECT event_id FROM billing_events FINAL")
            with pytest.raises(DatabaseError):
                reader.query("SELECT event_id FROM billing_events FINAL SETTINGS max_rows_to_read=0")
        finally:
            reader.close()
    finally:
        writer.client.command(f"DROP USER IF EXISTS `{username}`", use_database=False)
        writer.client.command(f"DROP ROLE IF EXISTS `analytics_reader_{database}`", use_database=False)
        writer.client.command(f"DROP ROLE IF EXISTS `analytics_writer_{database}`", use_database=False)
        writer.client.command(f"DROP DATABASE IF EXISTS `{database}`", use_database=False)
        writer.close()
