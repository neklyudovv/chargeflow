import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from threading import Event
from unittest.mock import patch
from uuid import UUID

import pytest
from django.db import close_old_connections, transaction
from django.test import override_settings
from django.utils import timezone
from jsonschema import Draft202012Validator
from redis.exceptions import ConnectionError, ResponseError
from rest_framework.test import APIClient

from accounts.models import ApiKey, Organization
from events.models import OutboxMessage
from events.services import record_event
from events.tasks import prune_outbox, publish_outbox
from invoices.application.services import InvoiceService
from payments.application.services import PaymentService
from subscriptions.application.services import SubscriptionService
from subscriptions.models import Subscription


@pytest.fixture
def validate_billing_events(db):
    yield
    path = Path(__file__).resolve().parents[1] / "contracts" / "events.v1.schema.json"
    validator = Draft202012Validator(json.loads(path.read_text()))
    for row in OutboxMessage.objects.all():
        validator.validate({
            "event_id": str(row.event_id),
            "event_type": row.event_type,
            "schema_version": row.schema_version,
            "occurred_at": row.occurred_at.isoformat(),
            "organization_id": row.organization_id,
            "payload": row.payload,
        })


def payload(event_type):
    return OutboxMessage.objects.get(event_type=event_type).payload


def test_billing_and_events_roll_back_together(customer, plan, django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks() as callbacks:
        with pytest.raises(RuntimeError, match="abort"):
            with transaction.atomic():
                sub = SubscriptionService.create(customer, plan)
                assert sub.invoices.exists()
                assert set(OutboxMessage.objects.values_list("event_type", flat=True)) == {
                    "subscription.created", "invoice.issued", "entitlement.changed",
                }
                raise RuntimeError("abort")
    assert not Subscription.objects.exists()
    assert not OutboxMessage.objects.exists()
    assert callbacks == []


@pytest.mark.parametrize(("interval", "mrr"), [
    ("day", "365.2500"), ("week", "52.1760"), ("month", "12"), ("year", "1"),
])
@pytest.mark.usefixtures("validate_billing_events")
def test_trial_conversion_and_churn(customer, plan, interval, mrr):
    plan.price = Decimal("12")
    plan.interval = interval
    plan.trial_period_days = 7
    plan.save()
    sub = SubscriptionService.create(customer, plan, "signup")
    SubscriptionService.create(customer, plan, "signup")
    created = payload("subscription.created")
    assert created["status"] == "trial"
    assert Decimal(created["mrr_delta"]) == 0
    assert (created["subscription_id"], created["customer_id"], created["plan_id"]) == (
        sub.pk, customer.pk, plan.pk,
    )
    SubscriptionService.activate(sub)
    activated = payload("subscription.activated")
    assert Decimal(activated["mrr_delta"]) == Decimal(mrr)
    assert activated["movement_type"] == "new"
    plan.price = Decimal("20")
    plan.currency = "EUR"
    plan.interval = "day"
    plan.save()
    SubscriptionService.cancel(sub)
    invoice = sub.invoices.get()
    assert payload("invoice.canceled")["invoice_id"] == invoice.pk
    canceled = payload("subscription.canceled")
    assert Decimal(canceled["mrr_delta"]) == -Decimal(mrr)
    assert canceled["currency"] == activated["currency"] == "USD"
    assert canceled["canceled_reason"] == "voluntary"


@pytest.mark.usefixtures("validate_billing_events")
def test_reissue_and_recovery_capture_prior_failure_once(customer, plan):
    sub = SubscriptionService.create(customer, plan)
    assert Decimal(payload("subscription.created")["mrr_delta"]) == Decimal(plan.price)
    invoice = sub.invoices.get()
    first, _ = PaymentService._prepare(invoice.pk)
    PaymentService.settle(first, False, {"status": "declined", "payment_method_token": "private"})
    PaymentService.settle(first, False, {"status": "declined"})
    assert payload("payment.failed")["provider_response"] == {"status": "declined"}
    assert payload("invoice.failed")["dunning_attempt"] == 0
    assert Decimal(payload("subscription.overdue")["at_risk_mrr"]) == Decimal(plan.price)
    InvoiceService.reissue_for_retry(invoice)
    assert [row["dunning_attempt"] for row in OutboxMessage.objects.filter(
        event_type="invoice.issued"
    ).order_by("pk").values_list("payload", flat=True)] == [0, 1]
    second, _ = PaymentService._prepare(invoice.pk)
    PaymentService.settle(second, True, {"status": "ok"})
    PaymentService.settle(second, True, {"status": "ok"})
    assert payload("payment.succeeded")["is_recovery"] is True
    assert payload("invoice.paid")["attempts_to_success"] == 2
    assert Decimal(payload("subscription.activated")["mrr_delta"]) == 0
    assert set(OutboxMessage.objects.values_list("organization_id", flat=True)) == {customer.organization_id}


@pytest.mark.usefixtures("validate_billing_events")
def test_renewal_period_and_dunning_exhaustion(customer, plan):
    sub = SubscriptionService.create(customer, plan)
    due = timezone.now() - timedelta(hours=1)
    Subscription.objects.filter(pk=sub.pk).update(current_period_end=due)
    SubscriptionService.renew(sub)
    renewed = payload("subscription.renewed")
    assert renewed["current_period_start"] == due.isoformat()
    invoice = sub.invoices.latest("pk")
    for number in range(4):
        if number:
            InvoiceService.reissue_for_retry(invoice)
        attempt, _ = PaymentService._prepare(invoice.pk)
        PaymentService.settle(attempt, False, {"status": "declined"})
    overdue = payload("invoice.overdue")
    assert overdue["invoice_id"] == invoice.pk
    assert Decimal(overdue["total"]) == Decimal(plan.price)
    assert payload("subscription.canceled")["canceled_reason"] == "non_payment"


def test_event_log_pages_are_scoped_and_read_only(organization):
    other = Organization.objects.create(owner=organization.owner, name="Other")
    older = record_event(organization.pk, "invoice.paid", {"invoice_id": 1})
    record_event(other.pk, "invoice.paid", {"invoice_id": 2})
    newer = record_event(organization.pk, "payment.succeeded", {"invoice_id": 3})
    url = "/api/v1/events/"
    client = APIClient()
    assert client.get(url).status_code == 401
    _, key = ApiKey.create_for_organization(organization, scope="read")
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {key}")
    first = client.get(url, {"page_size": 1})
    assert first.status_code == 200
    assert first.data["results"][0]["event_id"] == str(newer.event_id)
    second = client.get(first.data["next"])
    assert second.data["next"] is None
    assert [row["event_id"] for row in second.data["results"]] == [str(older.event_id)]
    filtered = client.get(url, {"event_type": "invoice.paid"})
    assert [row["payload"] for row in filtered.data["results"]] == [{"invoice_id": 1}]
    assert client.post(url, {}, format="json").status_code == 405


def test_disabled_relay_preserves_pending_rows(organization, django_capture_on_commit_callbacks):
    with override_settings(REDIS_EVENTS_URL=""), django_capture_on_commit_callbacks() as callbacks:
        row = record_event(organization.pk, "invoice.paid", {"invoice_id": 1})
        publish_outbox()
    row.refresh_from_db()
    assert row.attempts == 0 and row.published_at is None
    assert callbacks == []


@override_settings(REDIS_EVENTS_URL="redis://events")
def test_failed_publish_retries_same_envelope(organization, django_capture_on_commit_callbacks):
    with patch.object(publish_outbox, "delay") as wake, django_capture_on_commit_callbacks(execute=True):
        row = record_event(organization.pk, "invoice.paid", {"invoice_id": 1})
        wake.assert_not_called()
    wake.assert_called_once_with()
    with patch("redis.Redis.from_url") as connect:
        pipe = connect.return_value.pipeline.return_value
        pipe.execute.side_effect = ConnectionError("disconnected")
        with pytest.raises(ConnectionError):
            publish_outbox()
        row.refresh_from_db()
        assert row.attempts == 1 and row.published_at is None
        pipe.execute.side_effect = None
        pipe.execute.return_value = [b"123-0"]
        publish_outbox()
        publish_outbox()
        first, retry = pipe.xadd.call_args_list
        assert first == retry
        stream, envelope = first.args
        assert stream == "chargeflow:events"
        assert first.kwargs == {"maxlen": 1000000, "approximate": True}
        assert UUID(envelope["event_id"]) == row.event_id
        assert int(envelope["schema_version"]) == 1
        assert int(envelope["organization_id"]) == organization.pk
        assert json.loads(envelope["payload"]) == row.payload
        assert envelope["occurred_at"] == row.occurred_at.isoformat()
    row.refresh_from_db()
    assert row.attempts == 2 and row.published_at is not None


@pytest.mark.django_db(transaction=True)
def test_concurrent_relay_skips_claimed_row(organization, settings):
    row = record_event(organization.pk, "invoice.paid", {"invoice_id": 1})
    settings.REDIS_EVENTS_URL = "redis://events"
    entered, release = Event(), Event()

    def send(**kwargs):
        entered.set()
        assert release.wait(5)
        return [b"123-0"]

    def relay():
        try:
            publish_outbox()
        finally:
            close_old_connections()

    with patch("redis.Redis.from_url") as connect, ThreadPoolExecutor(max_workers=2) as pool:
        pipe = connect.return_value.pipeline.return_value
        pipe.execute.side_effect = send
        first = pool.submit(relay)
        try:
            assert entered.wait(5)
            pool.submit(relay).result(timeout=3)
        finally:
            release.set()
        first.result(timeout=3)
        pipe.xadd.assert_called_once()
    row.refresh_from_db()
    assert row.published_at is not None


def test_partial_pipeline_acknowledges_only_successful_rows(organization, settings):
    rows = [record_event(organization.pk, "invoice.paid", {}) for _ in range(2)]
    settings.REDIS_EVENTS_URL = "redis://events"
    with patch("redis.Redis.from_url") as connect:
        pipe = connect.return_value.pipeline.return_value
        pipe.execute.side_effect = [[b"123-0", ResponseError("write failed")], [b"124-0"]]
        with pytest.raises(ResponseError):
            publish_outbox()
        for row in rows:
            row.refresh_from_db()
        assert rows[0].published_at is not None
        assert rows[1].published_at is None
        assert publish_outbox() == 1
        assert pipe.xadd.call_args.args[1]["event_id"] == str(rows[1].event_id)


def test_pruning_uses_publication_age(organization):
    old = timezone.now() - timedelta(days=8)
    rows = [record_event(organization.pk, "invoice.paid", {}) for _ in range(3)]
    OutboxMessage.objects.update(occurred_at=old)
    OutboxMessage.objects.filter(pk=rows[0].pk).update(published_at=old)
    OutboxMessage.objects.filter(pk=rows[1].pk).update(published_at=timezone.now())
    prune_outbox()
    assert set(OutboxMessage.objects.values_list("pk", flat=True)) == {rows[1].pk, rows[2].pk}
