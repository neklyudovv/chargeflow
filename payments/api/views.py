from django.conf import settings
from django.http import HttpResponse
from drf_spectacular.utils import OpenApiExample, OpenApiParameter, OpenApiTypes, extend_schema, extend_schema_view, inline_serializer
from rest_framework import mixins, serializers, viewsets
from rest_framework.decorators import action
from rest_framework.parsers import FormParser, JSONParser
from rest_framework.renderers import BaseRenderer, JSONRenderer
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import ProjectAccess
from accounts.request_context import get_request_organization
from config.api import APIError, ErrorResponse, get_idempotency_key
from payments.api.serializers import CreatePaymentAttemptRequest, PaymentAttemptResponse, PaymentEventRequest, PaymentEventResponse, PaymentFilters, PaymentConnectionRequest, PaymentConnectionResponse, ConnectorResponse
from payments.application.services import IdempotencyConflict, InvoiceNotPayable, PaymentService
from payments.domain.models import PaymentAttempt
from payments.infrastructure.signature import WebhookSignatureError, verify_webhook_signature
from payments.application.robokassa import receive_result
from payments.infrastructure.robokassa import RobokassaError
from payments.connections import ConnectionUnavailable


@extend_schema(tags=["Payments"])
@extend_schema_view(
    list=extend_schema(operation_id="listPaymentAttempts", summary="List payment attempts", description="", responses={200: PaymentAttemptResponse(many=True)}),
    retrieve=extend_schema(operation_id="getPaymentAttempt", summary="Get a payment attempt", description="", responses={200: PaymentAttemptResponse}),
)
class PaymentAttemptViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, mixins.CreateModelMixin, viewsets.GenericViewSet):
    serializer_class = PaymentAttemptResponse
    permission_classes = [ProjectAccess]
    organization_scoped = True
    timestamp_field = "attempted_at"
    filter_serializer_class = PaymentFilters

    def get_queryset(self):
        org = get_request_organization(self.request)
        return PaymentAttempt.objects.select_related("invoice").filter(organization=org) if org is not None else PaymentAttempt.objects.none()

    @extend_schema(
        operation_id="createPaymentAttempt", summary="Attempt an invoice payment",
        description="",
        request=CreatePaymentAttemptRequest, responses={201: PaymentAttemptResponse, 409: ErrorResponse, 503: ErrorResponse},
        parameters=[OpenApiParameter(name="Idempotency-Key", type={"type": "string", "minLength": 1, "maxLength": 255}, location=OpenApiParameter.HEADER, description="")],
        examples=[OpenApiExample("Pay an invoice", value={"invoice_id": 1}, request_only=True)],
    )
    def create(self, request, *args, **kwargs):
        if get_request_organization(request) is None:
            raise APIError("organization_required", "Select an organization before attempting payment.")
        serializer = CreatePaymentAttemptRequest(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        try:
            payment = PaymentService.attempt(serializer.validated_data["invoice"], idempotency_key=get_idempotency_key(request))
        except (RobokassaError, ConnectionUnavailable):
            raise APIError("service_unavailable", "Payment provider is temporarily unavailable.", status_code=503)
        except IdempotencyConflict as exc:
            raise APIError(exc.code, str(exc), status_code=409)
        except InvoiceNotPayable as exc:
            raise APIError(exc.code, str(exc))
        return Response(PaymentAttemptResponse(payment).data, status=201)


    @extend_schema(
        operation_id="createRobokassaCheckout", summary="Get a payment checkout URL",
        request=None, responses={200: inline_serializer("RobokassaCheckoutResponse", fields={
            "url": serializers.URLField(),
        }), 404: ErrorResponse},
    )
    @action(detail=True, methods=["post"])
    def checkout(self, request, pk=None):
        payment = self.get_object()
        if request.data:
            raise APIError("invalid_request", "This operation does not accept a request body.")
        try:
            from payments.connections import CONNECTORS
            checkout = CONNECTORS[payment.provider]["checkout"]
            if checkout is None:
                raise RobokassaError("This payment cannot be opened for checkout.")
            url = checkout(payment)
        except RobokassaError as exc:
            raise APIError("invalid_request", str(exc))
        response = Response({"url": url})
        response["Cache-Control"] = "no-store"
        return response


class PlainTextRenderer(BaseRenderer):
    media_type = "text/plain"
    format = "txt"
    charset = "utf-8"

    def render(self, data, accepted_media_type=None, renderer_context=None):
        if isinstance(data, str):
            return data.encode(self.charset)
        return JSONRenderer().render(data, accepted_media_type, renderer_context)


class RobokassaResultView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = []
    parser_classes = [FormParser]
    renderer_classes = [PlainTextRenderer, JSONRenderer]

    @extend_schema(
        operation_id="receiveRobokassaResult", tags=["Provider webhooks"],
        summary="Receive a Robokassa payment confirmation",
        request=inline_serializer("RobokassaResultRequest", fields={
            "OutSum": serializers.RegexField(r"^[0-9]{1,10}(?:\.[0-9]{1,6})?$"),
            "InvId": serializers.RegexField(r"^[1-9][0-9]{0,18}$"),
            "SignatureValue": serializers.RegexField(r"^[0-9a-fA-F]{64}$"),
            "Shp_cf": serializers.RegexField(r"^[a-f0-9]{32}$"),
            "Fee": serializers.CharField(required=False),
            "EMail": serializers.CharField(required=False),
            "PaymentMethod": serializers.CharField(required=False),
            "IncCurrLabel": serializers.CharField(required=False),
        }), responses={(200, "text/plain"): OpenApiTypes.STR}, auth=[],
    )
    def post(self, request):
        try:
            payment_id = receive_result(request.data)
        except RobokassaError:
            raise APIError("invalid_request", "Invalid Robokassa payment result.")
        return HttpResponse(f"OK{payment_id}", content_type="text/plain")


class WebhookView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = []

    @extend_schema(
        operation_id="receivePaymentEvent", tags=["Provider webhooks"], summary="Receive a signed payment event",
        description="",
        request=PaymentEventRequest, responses={200: PaymentEventResponse, 503: ErrorResponse}, auth=[],
        parameters=[OpenApiParameter(name="X-Webhook-Signature", type=OpenApiTypes.STR, location=OpenApiParameter.HEADER, required=True, description="")],
        examples=[OpenApiExample("Payment settled", value={"provider": "mock", "provider_event_id": "evt_example", "event_type": "payment.updated", "payload": {"payment_attempt_id": 1, "status": "success", "provider_charge_id": "charge_example"}}, request_only=True)],
    )
    def post(self, request):
        if not settings.WEBHOOK_SECRET:
            raise APIError("service_unavailable", "Payment event verification is temporarily unavailable.", status_code=503)
        try:
            verify_webhook_signature(request.body, request.headers.get("X-Webhook-Signature", ""))
        except WebhookSignatureError:
            raise APIError("invalid_webhook_signature", "Invalid or expired payment event signature.")
        serializer = PaymentEventRequest(data=request.data)
        serializer.is_valid(raise_exception=True)
        PaymentService.handle_webhook(**serializer.validated_data)
        return Response(PaymentEventResponse({"status": "ok"}).data)


class PaymentConnectorView(APIView):
    @extend_schema(tags=["Payments"], responses={200: ConnectorResponse(many=True)})
    def get(self, request):
        from payments.connections import CONNECTORS
        return Response([{"provider": name, "fields": spec["fields"]} for name, spec in CONNECTORS.items()])


class StrictConnectionJSONParser(JSONParser):
    def parse(self, stream, media_type=None, parser_context=None):
        import json
        from rest_framework.exceptions import ParseError
        def pairs(items):
            result = {}
            for key, value in items:
                if key in result:
                    raise ValueError
                result[key] = value
            return result
        try:
            return json.load(stream, object_pairs_hook=pairs)
        except (ValueError, UnicodeDecodeError):
            raise ParseError("Invalid JSON.") from None


class PaymentConnectionView(APIView):
    parser_classes = [FormParser, StrictConnectionJSONParser]

    def _organization(self, request):
        from accounts.authentication import ProjectPrincipal
        if isinstance(request.user, ProjectPrincipal):
            raise APIError("permission_denied", "Owner access required.", status_code=403)
        org = get_request_organization(request)
        if org is None:
            raise APIError("organization_required", "Select an organization.")
        if request.membership.role != "owner" or org.owner_id != request.user.pk:
            raise APIError("permission_denied", "Owner access required.", status_code=403)
        return org

    @extend_schema(tags=["Payments"], parameters=[OpenApiParameter("X-Organization-Id", int, OpenApiParameter.HEADER)], responses={200: PaymentConnectionResponse, 400: ErrorResponse, 404: ErrorResponse}, auth=[{"tokenAuth": []}])
    def get(self, request):
        from payments.connections import PaymentConnection
        org = self._organization(request)
        current = PaymentConnection.objects.filter(organization=org, active=True).first()
        if current is None:
            raise APIError("not_found", "No payment connection configured.", status_code=404)
        return Response(PaymentConnectionResponse(current).data)

    @extend_schema(tags=["Payments"], parameters=[OpenApiParameter("X-Organization-Id", int, OpenApiParameter.HEADER)], request=PaymentConnectionRequest, responses={200: PaymentConnectionResponse, 400: ErrorResponse, 503: ErrorResponse}, auth=[{"tokenAuth": []}])
    def put(self, request):
        from payments.connections import ConnectionUnavailable, replace_connection
        org = self._organization(request)
        serializer = PaymentConnectionRequest(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            current = replace_connection(org, serializer.validated_data)
        except ConnectionUnavailable:
            raise APIError("service_unavailable", "Payment connection is unavailable.", status_code=503)
        except ValueError:
            raise APIError("invalid_request", "Invalid payment connection.")
        return Response(PaymentConnectionResponse(current).data)
