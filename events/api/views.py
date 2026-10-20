from drf_spectacular.utils import extend_schema, extend_schema_view
from rest_framework import mixins, viewsets

from accounts.request_context import get_request_organization
from events.api.serializers import EventFilters, EventResponse
from events.models import OutboxMessage


@extend_schema(tags=["Events"])
@extend_schema_view(
    list=extend_schema(operation_id="listEvents", summary="List billing events", description="",
                       responses={200: EventResponse(many=True)}),
)
class EventViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    serializer_class = EventResponse
    organization_scoped = True
    timestamp_field = "occurred_at"
    filter_serializer_class = EventFilters

    def get_queryset(self):
        org = get_request_organization(self.request)
        if org is None:
            return OutboxMessage.objects.none()
        return OutboxMessage.objects.filter(organization_id=org.pk)
