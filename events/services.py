import uuid

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from events.models import AnalyticsFact, OutboxMessage
from events.tasks import publish_outbox


@transaction.atomic
def record_event(organization_id, event_type, payload):
    """Append a fact within the caller's billing transaction."""
    event_id = uuid.uuid4()
    occurred_at = timezone.now()
    row = OutboxMessage.objects.create(
        event_id=event_id,
        organization_id=organization_id,
        event_type=event_type,
        payload=payload,
        occurred_at=occurred_at,
        notification_processed_at=None if settings.NOTIFICATIONS_ENABLED else timezone.now(),
    )
    AnalyticsFact.objects.create(
        event_id=event_id,
        event_type=event_type,
        schema_version=row.schema_version,
        organization_id=organization_id,
        occurred_at=occurred_at,
        payload=payload,
    )
    if settings.REDIS_EVENTS_URL:
        transaction.on_commit(publish_outbox.delay, robust=True)
    return row
