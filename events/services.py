from django.conf import settings
from django.db import transaction

from events.models import OutboxMessage
from events.tasks import publish_outbox


def record_event(organization_id, event_type, payload):
    """Append a fact within the caller's billing transaction."""
    row = OutboxMessage.objects.create(
        organization_id=organization_id, event_type=event_type, payload=payload,
    )
    if settings.REDIS_EVENTS_URL:
        transaction.on_commit(publish_outbox.delay, robust=True)
    return row
