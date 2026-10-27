from rest_framework import serializers

from config.api import OptionalFieldsMixin, Request, TimeFilters
from webhooks.models import WebhookAttempt, WebhookDelivery, WebhookEndpoint
from webhooks.transport import resolve_destination


class CreateWebhookEndpointRequest(Request):
    url = serializers.URLField(max_length=2048)
    event_types = serializers.ListField(
        child=serializers.RegexField(r"^[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*$", max_length=64),
        min_length=1, allow_empty=False,
    )

    def validate_url(self, value):
        try:
            resolve_destination(value)
        except (OSError, TimeoutError, ValueError):
            raise serializers.ValidationError("Must be a public HTTPS destination.") from None
        return value

    def validate_event_types(self, value):
        if len(set(value)) != len(value):
            raise serializers.ValidationError("Event types must be unique.")
        return value


class UpdateWebhookEndpointRequest(OptionalFieldsMixin, CreateWebhookEndpointRequest):
    enabled = serializers.BooleanField(required=False)


class WebhookEndpointResponse(serializers.ModelSerializer):
    class Meta:
        model = WebhookEndpoint
        fields = ["id", "url", "event_types", "enabled", "created_at", "updated_at"]
        read_only_fields = fields


class WebhookEndpointCreatedResponse(WebhookEndpointResponse):
    signing_secret = serializers.CharField(read_only=True)

    class Meta(WebhookEndpointResponse.Meta):
        fields = [*WebhookEndpointResponse.Meta.fields, "signing_secret"]


class WebhookEndpointFilters(TimeFilters):
    enabled = serializers.BooleanField(required=False)


class WebhookAttemptResponse(serializers.ModelSerializer):
    class Meta:
        model = WebhookAttempt
        fields = ["number", "started_at", "completed_at", "outcome", "status_code"]
        read_only_fields = fields


class WebhookDeliveryResponse(serializers.ModelSerializer):
    endpoint_id = serializers.UUIDField(read_only=True)
    attempt_log = WebhookAttemptResponse(many=True, read_only=True)

    class Meta:
        model = WebhookDelivery
        fields = [
            "id", "endpoint_id", "event_id", "event_type", "status", "attempts",
            "last_status_code", "created_at", "completed_at", "attempt_log",
        ]
        read_only_fields = fields


class WebhookDeliveryFilters(TimeFilters):
    status = serializers.ChoiceField(choices=WebhookDelivery.Status.choices, required=False)
    event_type = serializers.CharField(max_length=64, required=False)
