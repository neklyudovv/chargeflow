from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from events.services import record_event
from webhooks.models import WebhookDelivery
from webhooks.models import WebhookEndpoint
from webhooks.services import prepare_deliveries
from webhooks.tasks import deliver_webhook, sweep_webhooks

pytestmark = pytest.mark.django_db


@pytest.fixture
def endpoint(organization):
    return WebhookEndpoint.objects.create(
        organization=organization,
        url="https://receiver.example/hooks/billing",
        event_types=["invoice.paid"],
        signing_secret="test-secret",
    )


def test_expired_final_attempt_is_terminal_without_an_unbounded_send(organization, endpoint, settings):
    settings.WEBHOOK_MAX_ATTEMPTS = 1
    record_event(organization.pk, "invoice.paid", {"invoice_id": 1})
    prepare_deliveries()
    delivery = WebhookDelivery.objects.get()
    with patch("webhooks.services.send", side_effect=SystemExit):
        with pytest.raises(SystemExit):
            deliver_webhook(str(delivery.pk))
    WebhookDelivery.objects.filter(pk=delivery.pk).update(locked_until=timezone.now() - timedelta(seconds=1))
    with patch("webhooks.services.send") as sender:
        deliver_webhook(str(delivery.pk))
    delivery.refresh_from_db()
    sender.assert_not_called()
    assert delivery.status == "failed" and delivery.attempts == 1


def test_sweeper_isolates_enqueue_failures(organization, endpoint):
    for invoice_id in (1, 2):
        record_event(organization.pk, "invoice.paid", {"invoice_id": invoice_id})
    prepare_deliveries()
    with patch.object(deliver_webhook, "delay", side_effect=[RuntimeError, None]) as enqueue:
        assert sweep_webhooks() == 2
    assert enqueue.call_count == 2


def test_fanout_sweep_is_bounded(organization, endpoint, settings):
    settings.WEBHOOK_BATCH_SIZE = 1
    for invoice_id in (1, 2):
        record_event(organization.pk, "invoice.paid", {"invoice_id": invoice_id})
    assert prepare_deliveries() == 1
    assert WebhookDelivery.objects.count() == 1
