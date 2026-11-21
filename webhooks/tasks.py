from datetime import timedelta
import logging

from celery import shared_task
from django.conf import settings
from django.db.models import Q
from django.utils import timezone

from webhooks.models import WebhookDelivery
from webhooks.services import deliver, prepare_deliveries

logger = logging.getLogger(__name__)


@shared_task
def deliver_webhook(delivery_id):
    return deliver(delivery_id)


@shared_task
def sweep_webhooks():
    prepare_deliveries()
    now = timezone.now()
    due = WebhookDelivery.objects.filter(
        Q(status="pending", next_attempt_at__lte=now)
        | Q(status="in_flight", locked_until__lte=now)
    ).order_by("created_at").values_list("pk", flat=True)[:settings.WEBHOOK_BATCH_SIZE]
    for delivery_id in due:
        try:
            deliver_webhook.delay(str(delivery_id))
        except Exception:
            logger.error("Failed to enqueue webhook delivery %s", delivery_id)
    return len(due)


@shared_task
def prune_deliveries():
    cutoff = timezone.now() - timedelta(days=settings.WEBHOOK_DELIVERY_RETENTION_DAYS)
    count, _ = WebhookDelivery.objects.filter(
        status__in=["succeeded", "failed"], completed_at__lt=cutoff,
    ).delete()
    return count
