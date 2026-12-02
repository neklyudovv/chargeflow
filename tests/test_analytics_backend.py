import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import jwt
import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import Organization, OrganizationMembership, User
from events.models import AnalyticsFact
from events.reconciliation import reconcile_analytics
from events.services import record_event


def test_member_token_is_bound_to_membership(organization):
    member = User(email="member@example.invalid")
    member.set_password("member-password")
    member.save()
    OrganizationMembership.objects.create(
        organization=organization,
        user=member,
        role=OrganizationMembership.Role.MEMBER,
    )
    client = APIClient()
    client.force_authenticate(member)
    secret = "synthetic-stage11-signing-key-with-32-bytes"
    with override_settings(ANALYTICS_JWT_SECRET=secret):
        response = client.post("/api/v1/analytics/token/", {}, format="json")
    claims = jwt.decode(response.data["access_token"], secret, algorithms=["HS256"], audience="analytics")
    assert response.status_code == 200
    assert claims["org_id"] == organization.pk
    assert claims["role"] == "member"
    assert claims["sub"] == f"user:{member.pk}"


def test_human_cannot_mint_token_for_foreign_project(user):
    other_owner = User(email="other@example.invalid")
    other_owner.set_password("other-password")
    other_owner.save()
    foreign = Organization.objects.create(owner=other_owner, name="Foreign")
    OrganizationMembership.objects.create(
        organization=foreign,
        user=other_owner,
        role=OrganizationMembership.Role.OWNER,
    )
    client = APIClient()
    client.force_authenticate(user)
    client.credentials(HTTP_X_ORGANIZATION_ID=str(foreign.pk))
    with override_settings(ANALYTICS_JWT_SECRET="synthetic-stage11-signing-key-with-32-bytes"):
        response = client.post("/api/v1/analytics/token/", {}, format="json")
    assert response.status_code == 403


@pytest.mark.parametrize("secret", ["", "too-short", "change-me-" + "x" * 40])
def test_analytics_signing_secret_is_optional_but_strong_when_provided(secret):
    root = Path(__file__).resolve().parents[1]
    prefixes = ("DJANGO_", "POSTGRES_", "CELERY_", "WEBHOOK_", "REDIS_THROTTLE_", "ANALYTICS_", "CLICKHOUSE_")
    env = {name: value for name, value in os.environ.items() if not name.startswith(prefixes)}
    env.update(
        DJANGO_SECRET_KEY="a" * 60,
        WEBHOOK_SECRET="b" * 60,
        DJANGO_DEBUG="False",
        POSTGRES_HOST="localhost",
        POSTGRES_DB="chargeflow",
        POSTGRES_USER="chargeflow",
        POSTGRES_PASSWORD="c" * 40,
        CELERY_BROKER_URL="redis://localhost:6379/0",
        REDIS_THROTTLE_URL="redis://localhost:6379/1",
        CLICKHOUSE_URL="http://clickhouse.invalid:8123",
        CLICKHOUSE_DATABASE="analytics",
        CLICKHOUSE_READ_USERNAME="fixture_reader",
        CLICKHOUSE_READ_PASSWORD="synthetic-reader-secret",
        ANALYTICS_JWT_SECRET=secret,
    )
    result = subprocess.run(
        [sys.executable, "-c", "import config.settings"],
        cwd=root,
        env=env,
        text=True,
        capture_output=True,
    )
    if secret:
        assert result.returncode != 0
        assert "ANALYTICS_JWT_SECRET" in result.stderr
    else:
        assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("drift", ["missing", "payload", "projection"])
def test_reconciliation_logs_drift_and_replays_original_fact(organization, caplog, drift):
    event = record_event(organization.pk, "payment.succeeded", {
        "customer_id": 1,
        "subscription_id": 2,
        "plan_id": 3,
        "invoice_id": 4,
        "amount": "19.99",
        "currency": "USD",
        "mrr_delta": "1.25",
        "movement_type": "none",
        "status": "success",
    })
    fact_rows = []
    if drift == "payload":
        fact_rows = [{
            "event_id": str(event.event_id),
            "event_type": event.event_type,
            "schema_version": event.schema_version,
            "organization_id": event.organization_id,
            "occurred_at": event.occurred_at.isoformat(),
            "payload": '{"amount":"0","currency":"USD"}',
        }]
    if drift == "projection":
        fact_rows = [{
            "event_id": str(event.event_id),
            "event_type": event.event_type,
            "schema_version": event.schema_version,
            "organization_id": event.organization_id,
            "occurred_at": event.occurred_at.isoformat(),
            "payload": event.payload,
            "customer_id": 999,
            "subscription_id": 2,
            "plan_id": 3,
            "invoice_id": 4,
            "amount": "19.9900",
            "currency": "EUR",
            "mrr_delta": "9.0000",
            "movement_type": "churn",
            "status": "failed",
        }]
    with (
        override_settings(
            REDIS_EVENTS_URL="redis://events.invalid",
            CLICKHOUSE_URL="http://clickhouse.invalid:8123",
        ),
        patch("events.reconciliation.clickhouse_query", side_effect=[
            [{"event_count": 0, "payment_amount": "0"}],
            fact_rows,
        ]) as query,
        patch("events.reconciliation.replay_facts", return_value=1) as replay,
    ):
        groups, repaired = reconcile_analytics()
    assert (groups, repaired) == (1, 1)
    assert "analytics drift organization=" in caplog.text
    assert all("billing_events FINAL" in call.args[0] for call in query.call_args_list)
    assert [fact.event_id for fact in replay.call_args.args[0]] == [event.event_id]


def test_reconciliation_uses_projection_defaults_for_thin_facts(organization):
    event = record_event(organization.pk, "invoice.paid", {"invoice_id": 4})
    projected = {
        "event_id": str(event.event_id),
        "event_type": event.event_type,
        "schema_version": event.schema_version,
        "organization_id": event.organization_id,
        "occurred_at": event.occurred_at.isoformat(),
        "payload": event.payload,
        "customer_id": 0,
        "subscription_id": 0,
        "plan_id": 0,
        "invoice_id": 4,
        "amount": "0.0000",
        "currency": "",
        "mrr_delta": "0.0000",
        "movement_type": "none",
        "status": "",
    }
    with (
        override_settings(REDIS_EVENTS_URL="redis://events.invalid"),
        patch("events.reconciliation.clickhouse_query", side_effect=[
            [{"event_count": 1, "payment_amount": "0", "currency": ""}],
            [projected],
        ]),
        patch("events.reconciliation.replay_facts") as replay,
    ):
        groups, repaired = reconcile_analytics()
    assert (groups, repaired) == (1, 0)
    replay.assert_not_called()


@pytest.mark.parametrize(
    ("event_type", "payload", "projected_field", "projected_value"),
    [
        (
            "payment.failed",
            {"amount": "7.25", "provider_response": {"status": "declined"}},
            "projected_decline_reason",
            "failed",
        ),
        ("invoice.paid", {"total": "8.50", "attempts_to_success": 3}, "projected_attempts_to_success", 1),
        (
            "subscription.canceled",
            {"mrr_delta": "-9.75", "canceled_reason": "voluntary"},
            "projected_canceled_reason",
            "non_payment",
        ),
    ],
)
def test_reconciliation_repairs_promoted_metric_drift(
    organization, event_type, payload, projected_field, projected_value,
):
    event = record_event(organization.pk, event_type, payload)
    projected = {
        "event_id": str(event.event_id),
        "event_type": event.event_type,
        "schema_version": event.schema_version,
        "organization_id": event.organization_id,
        "occurred_at": event.occurred_at.isoformat(),
        "payload": event.payload,
        projected_field: projected_value,
    }
    with (
        override_settings(REDIS_EVENTS_URL="redis://events.invalid"),
        patch("events.reconciliation.clickhouse_query", side_effect=[
            [{"event_count": 1, "payment_amount": "0"}],
            [projected],
        ]),
        patch("events.reconciliation.replay_facts") as replay,
    ):
        groups, repaired = reconcile_analytics()
    assert (groups, repaired) == (1, 1)
    replayed = replay.call_args.args[0][0]
    assert replayed.event_type == event_type
    assert replayed.payload == payload


def test_reconciliation_compares_payment_totals_per_currency(organization):
    usd = record_event(organization.pk, "payment.succeeded", {"amount": "10", "currency": "USD"})
    eur = record_event(organization.pk, "payment.succeeded", {"amount": "20", "currency": "EUR"})
    with (
        override_settings(REDIS_EVENTS_URL="redis://events.invalid"),
        patch("events.reconciliation.clickhouse_query", side_effect=[
            [{"event_count": 1, "payment_amount": "20", "currency": "EUR"}],
            [{"event_count": 1, "payment_amount": "10", "currency": "USD"}],
            [],
        ]) as query,
        patch("events.reconciliation.replay_facts", return_value=2) as replay,
    ):
        groups, repaired = reconcile_analytics()
    assert (groups, repaired) == (2, 2)
    assert [call.args[1]["param_currency"] for call in query.call_args_list[:2]] == ["EUR", "USD"]
    assert {fact.event_id for fact in replay.call_args.args[0]} == {usd.event_id, eur.event_id}


@pytest.mark.django_db(transaction=True)
def test_ledger_migration_archives_all_retained_events_and_reverses():
    executor = MigrationExecutor(connection)
    executor.migrate([("events", "0003_notification_fanout_state")])
    old_apps = executor.loader.project_state([("events", "0003_notification_fanout_state")]).apps
    OutboxMessage = old_apps.get_model("events", "OutboxMessage")
    retained = [
        OutboxMessage(
            event_type="invoice.paid",
            organization_id=1,
            payload={"invoice_id": index},
            occurred_at=timezone.now(),
        )
        for index in range(501)
    ]
    OutboxMessage.objects.bulk_create(retained)
    expected = set(OutboxMessage.objects.values_list("event_id", flat=True))

    executor = MigrationExecutor(connection)
    executor.migrate([("events", "0004_analyticsfact")])
    apps = executor.loader.project_state([("events", "0004_analyticsfact")]).apps
    archived = apps.get_model("events", "AnalyticsFact")
    assert set(archived.objects.values_list("event_id", flat=True)) == expected
    assert archived.objects.count() == 501

    executor.migrate([("events", "0003_notification_fanout_state")])
    reversed_apps = executor.loader.project_state([("events", "0003_notification_fanout_state")]).apps
    assert reversed_apps.get_model("events", "OutboxMessage").objects.count() == 501
    executor = MigrationExecutor(connection)
    executor.migrate(executor.loader.graph.leaf_nodes())
    assert AnalyticsFact.objects.count() == 501
