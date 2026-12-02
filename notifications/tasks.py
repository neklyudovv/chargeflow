from datetime import timedelta

from celery import shared_task
from django.conf import settings
from django.utils import timezone

from notifications.models import Notification
from notifications.services import deliver, prepare_notifications


@shared_task
def deliver_notification(notification_id):
    return deliver(notification_id)


@shared_task
def sweep_notifications():
    prepare_notifications()
    pending = Notification.objects.filter(
        status=Notification.Status.PENDING,
        next_attempt_at__lte=timezone.now(),
    ).order_by(
        "next_attempt_at",
    ).values_list("pk", flat=True)[:settings.NOTIFICATION_BATCH_SIZE]
    for notification_id in pending:
        deliver_notification.delay(notification_id)
    return len(pending)


@shared_task
def prune_notifications():
    cutoff = timezone.now() - timedelta(days=settings.NOTIFICATION_RETENTION_DAYS)
    count, _ = Notification.objects.filter(
        status__in=[Notification.Status.SENT, Notification.Status.FAILED, Notification.Status.UNKNOWN],
        completed_at__lt=cutoff,
    ).delete()
    return count
