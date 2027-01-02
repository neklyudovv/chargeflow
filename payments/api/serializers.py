from drf_spectacular.utils import extend_schema_field, OpenApiTypes
from rest_framework import serializers

from accounts.request_context import get_request_organization
from config.api import Request, TimeFilters
from invoices.domain.models import Invoice
from payments.domain.models import PaymentAttempt, PaymentStatus
from payments.connections import CONNECTORS


class PaymentAttemptResponse(serializers.ModelSerializer):
    invoice_id = serializers.IntegerField(read_only=True)

    class Meta:
        model = PaymentAttempt
        fields = ["id", "invoice_id", "status", "amount", "currency", "provider", "provider_charge_id", "attempted_at", "needs_reconciliation"]
        read_only_fields = fields


class CreatePaymentAttemptRequest(Request):
    invoice_id = serializers.PrimaryKeyRelatedField(queryset=Invoice.objects.none(), source="invoice", pk_field=serializers.IntegerField(min_value=1))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        request = self.context.get("request")
        org = get_request_organization(request) if request is not None else None
        if org is not None:
            self.fields["invoice_id"].queryset = Invoice.objects.filter(organization=org)


class PaymentEventPayloadRequest(Request):
    payment_attempt_id = serializers.IntegerField(min_value=1)
    status = serializers.ChoiceField(choices=["success", "failed"])
    provider_charge_id = serializers.CharField(max_length=255, allow_blank=False)


class PaymentEventRequest(Request):
    provider = serializers.ChoiceField(choices=["mock"])
    provider_event_id = serializers.CharField(max_length=255)
    event_type = serializers.CharField(max_length=255)
    payload = PaymentEventPayloadRequest()

    def to_internal_value(self, data):
        if not isinstance(data, dict) or set(data) != {"provider", "provider_event_id", "event_type", "payload"}:
            raise serializers.ValidationError({"non_field_errors": ["Unknown or missing webhook fields."]})
        return super().to_internal_value(data)


class PaymentEventResponse(serializers.Serializer):
    status = serializers.ChoiceField(choices=["ok"])


class PaymentFilters(TimeFilters):
    status = serializers.ChoiceField(choices=PaymentStatus.choices, required=False)
    invoice_id = serializers.IntegerField(min_value=1, required=False)
    needs_reconciliation = serializers.BooleanField(required=False)


@extend_schema_field(OpenApiTypes.PASSWORD)
class SecretField(serializers.CharField):
    pass


class PaymentConnectionRequest(serializers.Serializer):
    provider = serializers.ChoiceField(choices=list(CONNECTORS))
    test_mode = serializers.BooleanField()
    merchant_login = serializers.CharField(required=False, max_length=255)
    password_1 = SecretField(required=False, write_only=True, max_length=255, trim_whitespace=False, style={"input_type": "password"})
    password_2 = SecretField(required=False, write_only=True, max_length=255, trim_whitespace=False, style={"input_type": "password"})

    def to_internal_value(self, data):
        if not isinstance(data, dict):
            raise serializers.ValidationError({"non_field_errors": ["Expected an object."]})
        if "test_mode" not in data:
            raise serializers.ValidationError({"test_mode": ["This field is required."]})
        if hasattr(data, "getlist") and any(len(data.getlist(key)) != 1 for key in data):
            raise serializers.ValidationError({"non_field_errors": ["Duplicate fields are not allowed."]})
        for name in ("merchant_login", "password_1", "password_2"):
            if name in data and (not isinstance(data[name], str) or not data[name].strip()):
                raise serializers.ValidationError({"non_field_errors": ["Invalid payment connection."]})
        return super().to_internal_value(data)

    def validate(self, attrs):
        if set(self.initial_data) - set(self.fields):
            raise serializers.ValidationError("Unknown field.")
        spec = CONNECTORS[attrs["provider"]]
        fields = spec["fields"]
        allowed = {field["name"] for field in fields} | {"provider"}
        if set(self.initial_data) - allowed or any(field["required"] and field["name"] not in attrs for field in fields):
            raise serializers.ValidationError("Invalid payment connection.")
        try:
            spec["validate_config"](attrs)
        except ValueError:
            raise serializers.ValidationError("Invalid payment connection.") from None
        return attrs


class PaymentConnectionResponse(serializers.Serializer):
    id = serializers.UUIDField()
    provider = serializers.CharField()
    merchant_login = serializers.CharField()
    test_mode = serializers.BooleanField()


class ConnectorFieldResponse(serializers.Serializer):
    name = serializers.CharField()
    type = serializers.CharField()
    required = serializers.BooleanField()
    secret = serializers.BooleanField()


class ConnectorResponse(serializers.Serializer):
    provider = serializers.CharField()
    fields = ConnectorFieldResponse(many=True)
