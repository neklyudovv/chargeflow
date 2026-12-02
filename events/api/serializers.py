from rest_framework import serializers

from config.api import TimeFilters
from events.models import OutboxMessage


class EventResponse(serializers.ModelSerializer):
    payload = serializers.DictField(read_only=True)

    class Meta:
        model = OutboxMessage
        fields = ["event_id", "event_type", "schema_version", "organization_id", "occurred_at", "payload"]
        read_only_fields = fields


class EventFilters(TimeFilters):
    event_type = serializers.CharField(max_length=64, required=False)
