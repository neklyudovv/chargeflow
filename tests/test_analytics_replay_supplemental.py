import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import call, patch
from uuid import uuid4

import pytest
from django.test import override_settings
from django.utils import timezone

from events.reconciliation import reconcile_analytics
from events.replay import replay_facts
from events.services import record_event


@override_settings(ANALYTICS_REPLAY_MAX_BACKLOG=500, ANALYTICS_REPLAY_WAIT_SECONDS=1)
def test_replay_waits_for_group_backlog_and_preserves_source_envelope():
    fact = SimpleNamespace(
        event_id=uuid4(),
        event_type="payment.succeeded",
        schema_version=1,
        occurred_at=timezone.now(),
        organization_id=7,
        payload={"amount": "12.50", "currency": "USD"},
    )
    with patch("redis.Redis.from_url") as connect, patch("events.replay.time.sleep") as sleep:
        client = connect.return_value
        client.xinfo_groups.side_effect = [
            [{b"name": b"analytics", b"lag": 500, b"pending": 0}],
            [{"name": "analytics", "lag": 499, "pending": 0}],
        ]

        assert replay_facts([fact], "redis://fixture") == 1

    sleep.assert_called_once_with(0.1)
    assert client.method_calls[:3] == [
        call.xinfo_groups("chargeflow:events"),
        call.xinfo_groups("chargeflow:events"),
        call.pipeline(transaction=False),
    ]
    fields = client.pipeline.return_value.xadd.call_args.args[1]
    assert fields == {
        "event_id": str(fact.event_id),
        "event_type": fact.event_type,
        "schema_version": fact.schema_version,
        "occurred_at": fact.occurred_at.isoformat(),
        "organization_id": fact.organization_id,
        "payload": json.dumps(fact.payload, separators=(",", ":")),
    }


@pytest.mark.parametrize(
    ("groups", "message"),
    [
        ([], "group is missing"),
        ([{"name": "analytics", "lag": None, "pending": 0}], "backlog is unknown"),
    ],
)
@override_settings(ANALYTICS_REPLAY_MAX_BACKLOG=500, ANALYTICS_REPLAY_WAIT_SECONDS=1)
def test_replay_rejects_unusable_consumer_group_without_publishing(groups, message):
    fact = SimpleNamespace()
    with patch("redis.Redis.from_url") as connect:
        client = connect.return_value
        client.xinfo_groups.return_value = groups
        with pytest.raises(ValueError, match=message):
            replay_facts([fact], "redis://fixture")
    client.pipeline.assert_not_called()


@override_settings(ANALYTICS_REPLAY_MAX_BACKLOG=500, ANALYTICS_REPLAY_WAIT_SECONDS=1)
def test_replay_timeout_does_not_publish_over_budget_batch():
    fact = SimpleNamespace()
    with patch("redis.Redis.from_url") as connect, patch(
        "events.replay.time.monotonic", side_effect=[0, 1]
    ):
        client = connect.return_value
        client.xinfo_groups.return_value = [{"name": "analytics", "lag": 500, "pending": 0}]
        with pytest.raises(ValueError, match="backlog.*deadline"):
            replay_facts([fact], "redis://fixture")
    client.pipeline.assert_not_called()


@pytest.mark.parametrize("drift", ["payment_attempt_id", "occurred_at"])
@override_settings(REDIS_EVENTS_URL="redis://fixture")
def test_reconciliation_repairs_promoted_id_and_microsecond_timestamp_drift(organization, drift):
    fact = record_event(organization.pk, "payment.succeeded", {
        "customer_id": 1,
        "subscription_id": 2,
        "plan_id": 3,
        "invoice_id": 4,
        "payment_attempt_id": 5,
        "amount": "12.50",
        "currency": "USD",
        "status": "success",
    })
    projected = {
        "event_id": str(fact.event_id),
        "event_type": fact.event_type,
        "schema_version": fact.schema_version,
        "organization_id": fact.organization_id,
        "occurred_at": fact.occurred_at.isoformat(),
        "payload": json.dumps(fact.payload),
        "projected_customer_id": 1,
        "projected_subscription_id": 2,
        "projected_plan_id": 3,
        "projected_invoice_id": 4,
        "projected_payment_attempt_id": 5,
        "projected_amount": "12.5000",
        "projected_currency": "USD",
        "projected_mrr_delta": "0.0000",
        "projected_movement_type": "none",
        "projected_status": "success",
    }
    if drift == "payment_attempt_id":
        projected["projected_payment_attempt_id"] = 999
    else:
        projected["occurred_at"] = (fact.occurred_at + timedelta(microseconds=1)).isoformat()
    with patch("events.reconciliation.clickhouse_query", side_effect=[
        [{"event_count": 1, "payment_amount": "12.5000"}],
        [projected],
    ]), patch("events.reconciliation.replay_facts", return_value=1) as replay:
        assert reconcile_analytics() == (1, 1)
    assert [row.event_id for row in replay.call_args.args[0]] == [fact.event_id]
