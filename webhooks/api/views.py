from drf_spectacular.utils import extend_schema, extend_schema_view
from rest_framework import mixins, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound
from rest_framework.permissions import SAFE_METHODS, BasePermission
from rest_framework.response import Response

from accounts.permissions import IsOrgAdmin
from accounts.request_context import get_request_organization
from config.api import APIError, ErrorResponse
from webhooks.api.serializers import (
    CreateWebhookEndpointRequest,
    UpdateWebhookEndpointRequest,
    WebhookDeliveryFilters,
    WebhookDeliveryResponse,
    WebhookEndpointCreatedResponse,
    WebhookEndpointFilters,
    WebhookEndpointResponse,
)
from webhooks.models import WebhookDelivery, WebhookEndpoint
from webhooks.services import (
    WebhookReplayConflict,
    WebhookReplayNotFound,
    create_endpoint,
    replay_delivery,
    update_endpoint,
)


class WebhookAccess(BasePermission):
    def has_permission(self, request, view):
        if request.method in SAFE_METHODS:
            return bool(request.user and request.user.is_authenticated)
        return IsOrgAdmin().has_permission(request, view)


@extend_schema(tags=["Outbound webhooks"])
@extend_schema_view(
    list=extend_schema(operation_id="listWebhookEndpoints", summary="List webhook endpoints", responses={200: WebhookEndpointResponse(many=True)}),
    retrieve=extend_schema(operation_id="getWebhookEndpoint", summary="Get a webhook endpoint", responses={200: WebhookEndpointResponse}),
    create=extend_schema(operation_id="createWebhookEndpoint", summary="Create a webhook endpoint", request=CreateWebhookEndpointRequest, responses={201: WebhookEndpointCreatedResponse}),
    partial_update=extend_schema(operation_id="updateWebhookEndpoint", summary="Update or disable a webhook endpoint", request=UpdateWebhookEndpointRequest, responses={200: WebhookEndpointResponse}),
)
class WebhookEndpointViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, mixins.CreateModelMixin, mixins.UpdateModelMixin, viewsets.GenericViewSet):
    serializer_class = WebhookEndpointResponse
    permission_classes = [WebhookAccess]
    http_method_names = ["get", "post", "patch", "head", "options"]
    organization_scoped = True
    filter_serializer_class = WebhookEndpointFilters

    def get_queryset(self):
        org = get_request_organization(self.request)
        return WebhookEndpoint.objects.filter(organization=org) if org is not None else WebhookEndpoint.objects.none()

    def create(self, request, *args, **kwargs):
        serializer = CreateWebhookEndpointRequest(data=request.data)
        serializer.is_valid(raise_exception=True)
        endpoint, secret = create_endpoint(get_request_organization(request), **serializer.validated_data)
        response = WebhookEndpointResponse(endpoint).data
        response["signing_secret"] = secret
        return Response(response, status=201)

    def partial_update(self, request, *args, **kwargs):
        endpoint_id = self.get_object().pk
        serializer = UpdateWebhookEndpointRequest(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        endpoint = update_endpoint(endpoint_id, **serializer.validated_data)
        return Response(WebhookEndpointResponse(endpoint).data)


@extend_schema(tags=["Outbound webhooks"])
@extend_schema_view(
    list=extend_schema(operation_id="listWebhookDeliveries", summary="List webhook deliveries", responses={200: WebhookDeliveryResponse(many=True)}),
    retrieve=extend_schema(operation_id="getWebhookDelivery", summary="Get a webhook delivery", responses={200: WebhookDeliveryResponse}),
)
class WebhookDeliveryViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    serializer_class = WebhookDeliveryResponse
    permission_classes = [WebhookAccess]
    organization_scoped = True
    timestamp_field = "created_at"
    filter_serializer_class = WebhookDeliveryFilters

    def get_queryset(self):
        org = get_request_organization(self.request)
        if org is None:
            return WebhookDelivery.objects.none()
        return WebhookDelivery.objects.filter(organization=org).prefetch_related("attempt_log")

    @extend_schema(
        operation_id="replayWebhookDelivery", summary="Replay a terminal webhook delivery",
        request=None, responses={200: WebhookDeliveryResponse, 409: ErrorResponse},
    )
    @action(detail=True, methods=["post"])
    def replay(self, request, pk=None):
        delivery_id = self.get_object().pk
        try:
            delivery = replay_delivery(delivery_id)
        except WebhookReplayNotFound:
            raise NotFound from None
        except WebhookReplayConflict:
            raise APIError("webhook_replay_conflict", "Only terminal deliveries for enabled endpoints can be replayed.", status_code=409) from None
        return Response(WebhookDeliveryResponse(delivery).data)
