from django.conf import settings
from django.db import transaction
from django.utils import timezone

from events.models import OutboxMessage
from events.tasks import publish_outbox


def record_event(organization_id, event_type, payload):
    """Append a fact within the caller's billing transaction."""
    row = OutboxMessage.objects.create(
        organization_id=organization_id,
        event_type=event_type,
        payload=payload,
        notification_processed_at=None if settings.NOTIFICATIONS_ENABLED else timezone.now(),
    )
    if settings.REDIS_EVENTS_URL:
        transaction.on_commit(publish_outbox.delay, robust=True)
    return row
