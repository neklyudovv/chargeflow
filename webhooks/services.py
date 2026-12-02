import hashlib
import hmac
import json
import secrets
import uuid
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from events.models import OutboxMessage
from webhooks.models import WebhookAttempt, WebhookDelivery, WebhookEndpoint
from webhooks.transport import send


def prepare_deliveries():
    prepared = 0
    for _ in range(settings.WEBHOOK_BATCH_SIZE):
        with transaction.atomic():
            event = OutboxMessage.objects.select_for_update(skip_locked=True).filter(
                webhook_processed_at__isnull=True,
            ).order_by("id").first()
            if event is None:
                return prepared
            endpoints = WebhookEndpoint.objects.filter(
                organization_id=event.organization_id,
                enabled=True,
                created_at__lte=event.occurred_at,
            )
            now = timezone.now()
            body = json.dumps({
                "event_id": str(event.event_id),
                "event_type": event.event_type,
                "schema_version": event.schema_version,
                "organization_id": event.organization_id,
                "occurred_at": event.occurred_at.isoformat(),
                "payload": event.payload,
            }, separators=(",", ":"), ensure_ascii=False).encode()
            for endpoint in endpoints:
                if event.event_type not in endpoint.event_types:
                    continue
                _, created = WebhookDelivery.objects.get_or_create(
                    endpoint=endpoint,
                    event_id=event.event_id,
                    defaults={
                        "organization_id": event.organization_id,
                        "outbox_message": event,
                        "event_type": event.event_type,
                        "body": body,
                        "next_attempt_at": now,
                    },
                )
                prepared += int(created)
            event.webhook_processed_at = now
            event.save(update_fields=["webhook_processed_at"])
    return prepared


def create_endpoint(organization, **data):
    secret = secrets.token_urlsafe(32)
    endpoint = WebhookEndpoint.objects.create(
        organization=organization, signing_secret=secret, **data,
    )
    return endpoint, secret


@transaction.atomic
def update_endpoint(endpoint_id, **changes):
    endpoint = WebhookEndpoint.objects.select_for_update().get(pk=endpoint_id)
    for field, value in changes.items():
        setattr(endpoint, field, value)
    endpoint.save(update_fields=[*changes, "updated_at"])
    return endpoint


class WebhookReplayConflict(Exception):
    pass


class WebhookReplayNotFound(Exception):
    pass


@transaction.atomic
def replay_delivery(delivery_id):
    delivery = WebhookDelivery.objects.select_for_update().select_related("endpoint").filter(pk=delivery_id).first()
    if delivery is None:
        raise WebhookReplayNotFound
    if not delivery.endpoint.enabled or delivery.status not in (
        WebhookDelivery.Status.SUCCEEDED, WebhookDelivery.Status.FAILED,
    ):
        raise WebhookReplayConflict
    delivery.status = WebhookDelivery.Status.PENDING
    delivery.cycle_attempts = 0
    delivery.next_attempt_at = timezone.now()
    delivery.completed_at = None
    delivery.last_status_code = None
    delivery.save(update_fields=[
        "status", "cycle_attempts", "next_attempt_at", "completed_at", "last_status_code",
    ])
    return delivery


def prune_expired_deliveries(cutoff):
    deleted = 0
    while True:
        with transaction.atomic():
            delivery_ids = list(
                WebhookDelivery.objects.select_for_update().filter(
                    status__in=[WebhookDelivery.Status.SUCCEEDED, WebhookDelivery.Status.FAILED],
                    completed_at__lt=cutoff,
                ).order_by("completed_at").values_list("pk", flat=True)[:settings.WEBHOOK_BATCH_SIZE]
            )
            if not delivery_ids:
                return deleted
            count, _ = WebhookDelivery.objects.filter(pk__in=delivery_ids).delete()
            deleted += count


def claim_delivery(delivery_id):
    now = timezone.now()
    with transaction.atomic():
        delivery = WebhookDelivery.objects.select_for_update().select_related("endpoint").filter(pk=delivery_id).first()
        if delivery is None or delivery.status in (WebhookDelivery.Status.SUCCEEDED, WebhookDelivery.Status.FAILED):
            return None
        if not delivery.endpoint.enabled:
            return None
        if delivery.status == WebhookDelivery.Status.IN_FLIGHT and delivery.locked_until and delivery.locked_until > now:
            return None
        if delivery.status == WebhookDelivery.Status.PENDING and delivery.next_attempt_at > now:
            return None
        if delivery.cycle_attempts >= settings.WEBHOOK_MAX_ATTEMPTS:
            delivery.status = WebhookDelivery.Status.FAILED
            delivery.completed_at = now
            delivery.locked_until = None
            delivery.lease_token = None
            delivery.save(update_fields=["status", "completed_at", "locked_until", "lease_token"])
            WebhookAttempt.objects.filter(delivery=delivery, completed_at__isnull=True).update(
                completed_at=now, outcome="lease_expired",
            )
            return None
        if delivery.status == WebhookDelivery.Status.IN_FLIGHT:
            WebhookAttempt.objects.filter(delivery=delivery, completed_at__isnull=True).update(
                completed_at=now, outcome="lease_expired",
            )
        delivery.attempts += 1
        delivery.cycle_attempts += 1
        delivery.status = WebhookDelivery.Status.IN_FLIGHT
        delivery.locked_until = now + timedelta(seconds=settings.WEBHOOK_LEASE_SECONDS)
        delivery.lease_token = uuid.uuid4()
        delivery.save(update_fields=["attempts", "cycle_attempts", "status", "locked_until", "lease_token"])
        WebhookAttempt.objects.create(delivery=delivery, number=delivery.attempts, started_at=now)
        return delivery, delivery.lease_token


def deliver(delivery_id):
    claimed = claim_delivery(delivery_id)
    if claimed is None:
        return False
    delivery, token = claimed
    body = bytes(delivery.body)
    timestamp = str(int(timezone.now().timestamp()))
    signature = hmac.new(
        delivery.endpoint.signing_secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256,
    ).hexdigest()
    headers = {
        "Content-Type": "application/json",
        "X-Webhook-Signature": f"t={timestamp},v1={signature}",
        "X-Webhook-Id": str(delivery.pk),
        "X-Webhook-Event-Id": str(delivery.event_id),
    }
    status_code = None
    outcome = "network_error"
    try:
        status_code = send(delivery.endpoint.url, body, headers)
        outcome = "success" if 200 <= status_code < 300 else "http_error"
    except Exception:
        pass
    now = timezone.now()
    with transaction.atomic():
        current = WebhookDelivery.objects.select_for_update().filter(pk=delivery.pk, lease_token=token).first()
        if current is None:
            return False
        attempt = WebhookAttempt.objects.get(delivery=current, number=current.attempts)
        attempt.completed_at = now
        attempt.outcome = outcome
        attempt.status_code = status_code
        attempt.save(update_fields=["completed_at", "outcome", "status_code"])
        current.last_status_code = status_code
        current.locked_until = None
        current.lease_token = None
        if outcome == "success":
            current.status = WebhookDelivery.Status.SUCCEEDED
            current.completed_at = now
        elif current.cycle_attempts >= settings.WEBHOOK_MAX_ATTEMPTS:
            current.status = WebhookDelivery.Status.FAILED
            current.completed_at = now
        else:
            current.status = WebhookDelivery.Status.PENDING
            delay = settings.WEBHOOK_RETRY_DELAYS[min(current.cycle_attempts - 1, len(settings.WEBHOOK_RETRY_DELAYS) - 1)]
            current.next_attempt_at = now + timedelta(seconds=delay)
        current.save(update_fields=[
            "last_status_code", "locked_until", "lease_token", "status", "completed_at", "next_attempt_at",
        ])
    return outcome == "success"
