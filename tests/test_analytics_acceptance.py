import json
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.db import transaction
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import ApiKey, Organization, OrganizationMembership
from events.models import OutboxMessage
from events.tasks import prune_outbox
from subscriptions.application.services import SubscriptionService


def test_read_principal_can_mint_only_its_project_token(organization, user):
    import jwt

    secret = "synthetic-stage11-signing-key-with-32-bytes"
    _, key = ApiKey.create_for_organization(organization, scope="read")
    client = APIClient()
    url = "/api/v1/analytics/token/"
    assert client.post(url, {}, format="json").status_code == 401
    other = Organization.objects.create(owner=user, name="Other project")
    OrganizationMembership.objects.create(organization=other, user=user, role="owner")
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {key}", HTTP_X_ORGANIZATION_ID=str(other.pk))
    with override_settings(ANALYTICS_JWT_SECRET=secret):
        response = client.post(url, {}, format="json")
    assert response.status_code == 200
    claims = jwt.decode(response.data["access_token"], secret, algorithms=["HS256"], audience="analytics")
    assert claims["org_id"] == organization.pk
    assert claims["role"] == "read" and isinstance(claims["sub"], str)
    assert claims["exp"] - claims["iat"] == response.data["expires_in"] == 600
    assert response["Cache-Control"] == "no-store"
    client.force_authenticate(user)
    client.credentials(HTTP_X_ORGANIZATION_ID=str(other.pk))
    with override_settings(ANALYTICS_JWT_SECRET=secret):
        response = client.post(url, {}, format="json")
    assert response.status_code == 200
    assert jwt.decode(response.data["access_token"], secret, algorithms=["HS256"], audience="analytics")["org_id"] == other.pk
    OrganizationMembership.objects.filter(user=user, organization=other).delete()
    assert client.post(url, {}, format="json").status_code == 403


def test_unconfigured_analytics_token_fails_clearly(organization):
    _, key = ApiKey.create_for_organization(organization, scope="read")
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {key}")
    with override_settings(ANALYTICS_JWT_SECRET=""):
        response = client.post("/api/v1/analytics/token/", {}, format="json")
    assert response.status_code == 503
    assert response.data["code"] == "service_unavailable"


def test_archived_facts_survive_pruning_and_backfill_has_no_customer_effects(customer, plan):
    from events.models import AnalyticsFact

    subscription = SubscriptionService.create(customer, plan)
    SubscriptionService.cancel(subscription)
    originals = {row.event_id: (row.event_type, row.payload, row.occurred_at) for row in OutboxMessage.objects.all()}
    assert originals
    assert {row.event_id: (row.event_type, row.payload, row.occurred_at) for row in AnalyticsFact.objects.all()} == originals
    old = timezone.now() - timedelta(days=8)
    OutboxMessage.objects.update(published_at=old, webhook_processed_at=old, notification_processed_at=old)
    prune_outbox()
    assert not OutboxMessage.objects.exists()
    assert AnalyticsFact.objects.count() == len(originals)
    before = (subscription.invoices.count(), subscription.invoices.get().payment_attempts.count())
    with override_settings(REDIS_EVENTS_URL="redis://fixture"), patch("redis.Redis.from_url") as connect:
        connect.return_value.pipeline.return_value.execute.return_value = [b"1-0"] * len(originals)
        connect.return_value.xinfo_groups.return_value = [{"name": "analytics", "lag": 0, "pending": 0}]
        for _ in range(2):
            call_command("emit_backfill", since="2000-01-01", stdout=StringIO())
        sends = connect.return_value.pipeline.return_value.xadd.call_args_list
    assert len(sends) == 2 * len(originals)
    for send in sends:
        stream, fields = send.args[:2]
        assert stream == "chargeflow:events"
        event_type, payload, occurred_at = originals[next(k for k in originals if str(k) == fields["event_id"])]
        assert fields["event_type"] == event_type
        assert json.loads(fields["payload"]) == payload
        assert fields["occurred_at"] == occurred_at.isoformat()
    assert not OutboxMessage.objects.exists()
    assert before == (subscription.invoices.count(), subscription.invoices.get().payment_attempts.count())


def test_archive_rolls_back_with_billing(customer, plan):
    from events.models import AnalyticsFact

    with pytest.raises(RuntimeError, match="abort"):
        with transaction.atomic():
            SubscriptionService.create(customer, plan)
            assert AnalyticsFact.objects.exists()
            raise RuntimeError("abort")
    assert not AnalyticsFact.objects.exists()
    assert not OutboxMessage.objects.exists()


def test_removed_membership_is_not_recreated_by_token_issuer(organization, user):
    OrganizationMembership.objects.filter(user=user).delete()
    client = APIClient()
    client.force_authenticate(user)
    client.credentials(HTTP_X_ORGANIZATION_ID=str(organization.pk))
    with override_settings(ANALYTICS_JWT_SECRET="synthetic-stage11-signing-key-with-32-bytes"):
        response = client.post("/api/v1/analytics/token/", {}, format="json")
    assert response.status_code == 403
    assert not OrganizationMembership.objects.filter(user=user).exists()
