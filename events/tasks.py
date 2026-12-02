import json
from datetime import timedelta

from celery import shared_task
from django.conf import settings
from django.db import transaction
from django.db.models import F
from django.utils import timezone
from redis import Redis
from redis.exceptions import RedisError

from events.models import OutboxMessage


def stream_fields(row):
    return {
        "event_id": str(row.event_id),
        "event_type": row.event_type,
        "schema_version": row.schema_version,
        "occurred_at": row.occurred_at.isoformat(),
        "organization_id": row.organization_id,
        "payload": json.dumps(row.payload, separators=(",", ":")),
    }


@shared_task
def publish_outbox():
    if not settings.REDIS_EVENTS_URL:
        return 0
    failure = None
    with transaction.atomic():
        rows = list(
            OutboxMessage.objects.select_for_update(skip_locked=True)
            .filter(published_at__isnull=True).order_by("id")[:500]
        )
        if not rows:
            return 0
        OutboxMessage.objects.filter(pk__in=[row.pk for row in rows]).update(attempts=F("attempts") + 1)
        client = Redis.from_url(settings.REDIS_EVENTS_URL, socket_connect_timeout=5, socket_timeout=5)
        published = []
        try:
            pipeline = client.pipeline(transaction=False)
            for row in rows:
                pipeline.xadd("chargeflow:events", stream_fields(row), maxlen=1000000, approximate=True)
            for row, reply in zip(rows, pipeline.execute(raise_on_error=False), strict=True):
                if isinstance(reply, RedisError):
                    failure = reply
                else:
                    published.append(row.pk)
        except RedisError as exc:
            # redis may have accepted the batch before the connection failed
            failure = exc
        finally:
            client.close()
        if published:
            OutboxMessage.objects.filter(pk__in=published).update(published_at=timezone.now())
    if failure is not None:
        raise failure
    return len(published)


@shared_task
def prune_outbox():
    from notifications.services import prepare_notifications
    from webhooks.services import prepare_deliveries

    prepare_notifications()
    prepare_deliveries()
    cutoff = timezone.now() - timedelta(days=7)
    count, _ = OutboxMessage.objects.filter(
        published_at__lt=cutoff,
        notification_processed_at__isnull=False,
        webhook_processed_at__isnull=False,
    ).filter(webhook_deliveries__isnull=True).delete()
    return count


@shared_task(autoretry_for=(OSError, RedisError), retry_backoff=True, retry_kwargs={"max_retries": 5})
def reconcile_analytics_task():
    from events.reconciliation import reconcile_analytics

    return reconcile_analytics()
