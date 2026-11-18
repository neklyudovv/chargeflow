import json
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from urllib.parse import urlparse
from uuid import uuid4

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError
from fastapi.testclient import TestClient
from redis import Redis
from redis.exceptions import RedisError

from analytics.app.api import create_app
from analytics.app.config import Settings
from analytics.app.consumer import Consumer
from analytics.app.dlq import replay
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


def test_daily_rollup_stays_bounded_above_ten_thousand_facts(analytics_stack):
    store, _, client, _ = analytics_stack
    historical = [
        fact(
            "payment.succeeded", "01-01", invoice_id=index, payment_attempt_id=index,
            status="success", is_recovery=False,
        )
        for index in range(1, 10002)
    ]
    store.insert_events([
        *historical,
        fact("payment.succeeded", "02-01", invoice_id=10002, payment_attempt_id=10002, status="success", is_recovery=False),
    ])
    store.client.set_client_setting("max_result_rows", 4)
    response = client.get(
        "/v1/revenue/timeseries",
        params={"from": "2026-02-01", "to": "2026-02-02", "currency": "USD"},
        headers=auth(),
    )
    assert response.status_code == 200
    assert Decimal(response.json()["data"][0]["amount"]) == Decimal("12.50")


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
    query = {"from": "2026-01-01", "to": "2026-02-01", "currency": "USD"}
    client = analytics_stack[2]
    overview = client.get("/v1/overview", params=query, headers=auth()).json()["data"]
    subscriptions = client.get("/v1/subscriptions/timeseries", params=query, headers=auth()).json()["data"]
    assert Decimal(overview["mrr"]) == 0
    assert subscriptions[-1]["canceled"] == 1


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
    monkeypatch.setattr(redis_client, "eval", lambda *args: (_ for _ in ()).throw(RedisError("synthetic DLQ outage")))
    with pytest.raises(RedisError, match="synthetic DLQ outage"):
        consumer.process_messages(redis_client.xclaim("chargeflow:events", "analytics", "poison-edge", 0, [second_id]))
    assert redis_client.xpending("chargeflow:events", "analytics")["pending"] == 1


@pytest.mark.parametrize("invalid_fields", [
    {"amount": "0.00001"},
    {"provider_response": "malformed"},
    {"canceled_reason": 123},
])
def test_unrepresentable_fact_does_not_block_valid_batch(analytics_stack, invalid_fields):
    store, redis_client, _, _ = analytics_stack
    consumer = Consumer(redis_client, store, consumer_name="representation-edge")
    invalid = fact("payment.succeeded", "01-05", status="success", is_recovery=False, **invalid_fields)
    valid = fact("payment.succeeded", "01-06", payment_attempt_id=2, status="success", is_recovery=False)
    for event in (invalid, valid):
        redis_client.xadd("chargeflow:events", {
            key: json.dumps(value) if key == "payload" else str(value)
            for key, value in event.items()
        })
    consumer.run_once(block_ms=1)
    assert store.client.query("SELECT count() FROM billing_events FINAL").result_rows[0][0] == 1
    assert redis_client.xpending("chargeflow:events", "analytics")["pending"] == 1


def test_consumer_heartbeat_requires_both_dependencies(analytics_stack, monkeypatch, tmp_path):
    store, redis_client, _, _ = analytics_stack
    consumer = Consumer(redis_client, store, consumer_name="heartbeat-edge")
    heartbeat = tmp_path / "heartbeat"
    consumer.record_heartbeat(heartbeat)
    assert heartbeat.exists()
    failed = tmp_path / "failed-heartbeat"
    monkeypatch.setattr(store, "ping", lambda: False)
    with pytest.raises(RuntimeError, match="dependencies"):
        consumer.record_heartbeat(failed)
    assert not failed.exists()


def test_dlq_replay_keeps_source_when_stream_append_fails(analytics_stack):
    _, redis_client, _, _ = analytics_stack
    envelope = json.dumps({"event_id": str(uuid4()), "payload": "{}"})
    message_id = redis_client.xadd("chargeflow:events:dlq", {"envelope": envelope})
    redis_client.set("chargeflow:events", "wrong-type-fixture")
    with pytest.raises(RedisError):
        replay(redis_client, message_id)
    assert redis_client.xlen("chargeflow:events:dlq") == 1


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
    monkeypatch.setenv("ANALYTICS_QUERY_MAX_ROWS_TO_READ", "100")
    monkeypatch.setenv("ANALYTICS_JWT_SECRET", "synthetic-stage11-signing-key-with-32-bytes")
    monkeypatch.setenv("ANALYTICS_THROTTLE_PER_MINUTE", "1000")
    settings = Settings()
    writer = ClickHouseStore(settings)
    redis_client = Redis.from_url(settings.redis_events_url, decode_responses=True)
    try:
        writer.migrate()
        writer.insert_events([fact("subscription.created", "01-01", subscription_id=index, customer_id=index) for index in (1, 2)])
        parsed = urlparse(settings.clickhouse_url)
        assert parsed.hostname and (parsed.port or (8443 if parsed.scheme == "https" else 8123))
        monkeypatch.setenv("CLICKHOUSE_USERNAME", "")
        monkeypatch.setenv("CLICKHOUSE_PASSWORD", "")
        app = create_app(settings=Settings(), redis_client=redis_client)
        with TestClient(app) as client:
            assert client.get("/health/").status_code == 200
            query = {"from": "2026-01-01", "to": "2026-02-01", "currency": "USD"}
            assert client.get("/v1/overview", params=query, headers=auth(role="read_write")).status_code == 200
            with pytest.raises(DatabaseError):
                app.state.store.client.command("TRUNCATE TABLE billing_events")
            with pytest.raises(DatabaseError):
                app.state.store.client.query("SELECT event_id FROM billing_events FINAL SETTINGS max_rows_to_read=101")
            with pytest.raises(DatabaseError):
                app.state.store.client.query("SELECT 1 SETTINGS max_execution_time=6")
            with pytest.raises(DatabaseError):
                app.state.store.client.query("SELECT 1 SETTINGS max_result_rows=10001")
            with pytest.raises(DatabaseError):
                app.state.store.client.query("SELECT 1 SETTINGS result_overflow_mode='break'")
        monkeypatch.setenv("CLICKHOUSE_USERNAME", settings.clickhouse_username)
        monkeypatch.setenv("CLICKHOUSE_PASSWORD", settings.clickhouse_password)
        monkeypatch.setenv("CLICKHOUSE_READ_USERNAME", "")
        monkeypatch.setenv("CLICKHOUSE_READ_PASSWORD", "")
        consumer_store = ClickHouseStore(Settings())
        try:
            consumer_store.insert_events([
                fact("payment.succeeded", "01-02", payment_attempt_id=99, status="success", is_recovery=False),
            ])
        finally:
            consumer_store.close()
    finally:
        writer.client.command(f"DROP USER IF EXISTS `{username}`", use_database=False)
        writer.client.command(f"DROP ROLE IF EXISTS `analytics_reader_{database}`", use_database=False)
        writer.client.command(f"DROP ROLE IF EXISTS `analytics_writer_{database}`", use_database=False)
        writer.client.command(f"DROP DATABASE IF EXISTS `{database}`", use_database=False)
        writer.close()
        redis_client.close()


def test_configured_api_connection_failure_is_sanitized(monkeypatch):
    monkeypatch.setattr(
        "analytics.app.api.ClickHouseStore",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("secret detail")),
    )
    settings = Settings()
    with pytest.raises(RuntimeError, match="ClickHouse connection failed") as exc_info:
        with TestClient(create_app(settings=settings, redis_client=object())):
            pass
    assert "secret detail" not in str(exc_info.value)


def test_only_api_requires_the_analytics_signing_secret(monkeypatch):
    monkeypatch.setenv("ANALYTICS_JWT_SECRET", "")
    settings = Settings()
    assert settings.analytics_jwt_secret == ""
    with pytest.raises(ValueError, match="must be configured for the analytics API"):
        create_app(settings=settings)


@pytest.mark.parametrize("readonly", [False, True])
def test_store_requires_only_the_active_principal(monkeypatch, readonly):
    active_user = "CLICKHOUSE_READ_USERNAME" if readonly else "CLICKHOUSE_USERNAME"
    active_password = "CLICKHOUSE_READ_PASSWORD" if readonly else "CLICKHOUSE_PASSWORD"
    monkeypatch.setenv(active_user, "")
    monkeypatch.setenv(active_password, "")
    with pytest.raises(ValueError, match="credentials must be configured"):
        ClickHouseStore(Settings(), readonly=readonly)
