from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from events.models import OutboxMessage
from events.services import record_event
from events.tasks import prune_outbox
from notifications.models import Notification
from notifications.services import deliver, prepare_notifications


pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def notification_settings(settings):
    settings.NOTIFICATIONS_ENABLED = True
    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    settings.DEFAULT_FROM_EMAIL = "billing@company.invalid"


def test_duplicate_failure_facts_prepare_each_semantic_kind_once(invoice, subscription):
    subscription.transition_to("active")
    invoice.transition_to("issued")
    invoice.transition_to("failed")
    for attempt in (1, 1, 0, 0):
        record_event(invoice.organization_id, "invoice.failed", {
            "invoice_id": invoice.pk,
            "dunning_attempt": attempt,
        })

    prepare_notifications()
    prepare_notifications()

    assert list(Notification.objects.order_by("kind").values_list("kind", flat=True)) == [
        "payment_failed", "update_card",
    ]


def test_interrupted_claim_becomes_unknown_without_smtp(notification_settings, customer, subscription, settings):
    row = Notification.objects.create(
        organization_id=customer.organization_id,
        customer_id=customer.pk,
        subscription_id=subscription.pk,
        kind="renewal_soon",
        status="sending",
        attempts=1,
        claimed_at=timezone.now() - timedelta(seconds=settings.NOTIFICATION_CLAIM_TIMEOUT_SECONDS + 1),
    )

    with patch("notifications.services.get_connection") as connect:
        prepare_notifications()
        deliver(row.pk)

    row.refresh_from_db()
    assert row.status == "unknown" and row.completed_at is not None
    connect.assert_not_called()


def test_outbox_pruning_processes_notification_fanout_before_deletion(organization):
    row = record_event(organization.pk, "invoice.failed", {"invoice_id": 999, "dunning_attempt": 0})
    old = timezone.now() - timedelta(days=8)
    OutboxMessage.objects.filter(pk=row.pk).update(
        published_at=old,
        webhook_processed_at=old,
        notification_processed_at=None,
    )

    prune_outbox()

    assert not OutboxMessage.objects.filter(pk=row.pk).exists()
