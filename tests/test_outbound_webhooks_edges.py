import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from unittest.mock import patch

import pytest
from django.db import close_old_connections
from django.db.models.deletion import Collector
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import Organization, OrganizationMembership, User
from events.services import record_event
from webhooks.models import WebhookDelivery, WebhookEndpoint
from webhooks.services import prepare_deliveries
from webhooks.tasks import deliver_webhook, prune_deliveries, sweep_webhooks
from webhooks.transport import resolve_destination


@pytest.mark.django_db(transaction=True)
def test_retention_and_replay_serialize():
    user = User.objects.create(username="race@example.com", email="race@example.com")
    organization = Organization.objects.create(owner=user, name="Retention fixture")
    OrganizationMembership.objects.create(organization=organization, user=user, role="owner")
    WebhookEndpoint.objects.create(
        organization=organization, url="https://receiver.example/hook",
        event_types=["invoice.paid"], signing_secret="test-secret",
    )
    record_event(organization.pk, "invoice.paid", {"invoice_id": 1})
    prepare_deliveries()
    delivery = WebhookDelivery.objects.get()
    with patch("webhooks.services.send", return_value=204):
        deliver_webhook(str(delivery.pk))
    WebhookDelivery.objects.filter(pk=delivery.pk).update(
        completed_at=timezone.now() - timedelta(days=8),
    )
    collected = Event()
    replied = Event()
    release = Event()
    original_delete = Collector.delete

    def hold_cleanup(collector):
        if WebhookDelivery in collector.data:
            collected.set()
            assert release.wait(5)
        return original_delete(collector)

    def cleanup():
        try:
            prune_deliveries()
        finally:
            close_old_connections()

    def replay():
        try:
            client = APIClient()
            client.force_authenticate(user)
            client.credentials(HTTP_X_ORGANIZATION_ID=str(organization.pk))
            status = client.post(
                f"/api/v1/webhook-deliveries/{delivery.pk}/replay/", {}, format="json",
            ).status_code
            replied.set()
            return status
        finally:
            close_old_connections()

    with patch.object(Collector, "delete", hold_cleanup), ThreadPoolExecutor(max_workers=2) as pool:
        deleting = pool.submit(cleanup)
        assert collected.wait(5)
        replaying = pool.submit(replay)
        replied.wait(1)
        release.set()
        deleting.result(timeout=5)
        status = replaying.result(timeout=5)
    assert (status == 200 and WebhookDelivery.objects.filter(pk=delivery.pk, status="pending").exists()) or (
        status == 404 and not WebhookDelivery.objects.filter(pk=delivery.pk).exists()
    )


@pytest.mark.django_db
def test_disabled_backlog_does_not_starve_enabled_endpoints(organization, settings):
    settings.WEBHOOK_BATCH_SIZE = 1
    disabled = WebhookEndpoint.objects.create(
        organization=organization, url="https://receiver.example/old",
        event_types=["invoice.paid"], signing_secret="test-secret",
    )
    record_event(organization.pk, "invoice.paid", {"invoice_id": 1})
    prepare_deliveries()
    WebhookEndpoint.objects.filter(pk=disabled.pk).update(enabled=False)
    enabled = WebhookEndpoint.objects.create(
        organization=organization, url="https://receiver.example/new",
        event_types=["invoice.paid"], signing_secret="test-secret",
    )
    record_event(organization.pk, "invoice.paid", {"invoice_id": 2})
    prepare_deliveries()
    expected = WebhookDelivery.objects.get(endpoint=enabled)
    with patch.object(deliver_webhook, "delay") as enqueue:
        sweep_webhooks()
    enqueue.assert_called_once_with(str(expected.pk))


def test_dns_slot_wait_and_lookup_share_total_deadline():
    slots = threading.BoundedSemaphore(1)
    slots.acquire()
    release = threading.Timer(0.08, slots.release)

    def lookup(*args, **kwargs):
        time.sleep(0.08)
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", 443))]

    release.start()
    started = time.monotonic()
    try:
        with (
            override_settings(WEBHOOK_TOTAL_TIMEOUT_SECONDS=0.12),
            patch("webhooks.transport.DNS_SLOTS", slots),
            patch("socket.getaddrinfo", side_effect=lookup),
        ):
            with pytest.raises(TimeoutError):
                resolve_destination("https://receiver.example/hook")
    finally:
        release.join(timeout=1)
    assert time.monotonic() - started < 0.18
