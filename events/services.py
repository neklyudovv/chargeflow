from events.models import OutboxMessage


def record_event(organization_id, event_type, payload):
    """Append a fact within the caller's billing transaction."""
    return OutboxMessage.objects.create(
        organization_id=organization_id, event_type=event_type, payload=payload,
    )
