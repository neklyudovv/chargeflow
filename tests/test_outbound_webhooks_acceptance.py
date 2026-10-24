import hashlib
import hmac
import json
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.apps import apps
from django.db import transaction
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import ApiKey, Organization, OrganizationMembership, User
from events.models import OutboxMessage
from events.services import record_event
from events.tasks import prune_outbox

pytestmark = pytest.mark.django_db
URL = '/api/v1/webhook-endpoints/'
LOG = '/api/v1/webhook-deliveries/'
DESTINATION = 'https://receiver.example/hooks/billing'


@pytest.fixture
def owner_client(organization):
    OrganizationMembership.objects.create(organization=organization, user=organization.owner, role='owner')
    client = APIClient()
    client.force_authenticate(organization.owner)
    client.credentials(HTTP_X_ORGANIZATION_ID=str(organization.pk))
    return client


@pytest.fixture
def endpoint(owner_client):
    with patch('socket.getaddrinfo', return_value=[(2, 1, 6, '', ('93.184.216.34', 443))]):
        response = owner_client.post(URL, {
            'url': DESTINATION, 'event_types': ['invoice.paid'],
        }, format='json')
    assert response.status_code == 201, response.content
    return response.json()


def deliveries():
    return apps.get_model('webhooks', 'WebhookDelivery').objects


def prepare():
    from webhooks.services import prepare_deliveries
    return prepare_deliveries()


def deliver(delivery):
    from webhooks.tasks import deliver_webhook
    deliver_webhook(str(delivery.pk))
    delivery.refresh_from_db()


def test_endpoint_administration_is_human_admin_only(owner_client, organization, endpoint):
    assert 'signing_secret' in endpoint
    detail = f"{URL}{endpoint['id']}/"
    assert 'signing_secret' not in owner_client.get(detail).json()
    member = User.objects.create(username='reader@example.com', email='reader@example.com')
    OrganizationMembership.objects.create(organization=organization, user=member, role='member')
    client = APIClient()
    client.force_authenticate(member)
    assert client.get(URL).status_code == 200
    assert client.patch(detail, {'enabled': False}, format='json').status_code == 403
    _, key = ApiKey.create_for_organization(organization, scope='read_write')
    client.force_authenticate(user=None)
    client.credentials(HTTP_AUTHORIZATION=f'Bearer {key}')
    assert client.post(URL, {'url': DESTINATION, 'event_types': ['invoice.paid']}, format='json').status_code == 403
    other = Organization.objects.create(owner=organization.owner, name='Another project')
    OrganizationMembership.objects.create(organization=other, user=other.owner, role='owner')
    owner_client.credentials(HTTP_X_ORGANIZATION_ID=str(other.pk))
    assert owner_client.get(detail).status_code == 404
    assert APIClient().get(URL).status_code == 401


def test_only_new_matching_project_facts_are_prepared_once(organization, owner_client):
    record_event(organization.pk, 'invoice.paid', {'invoice_id': 1})
    with patch('socket.getaddrinfo', return_value=[(2, 1, 6, '', ('93.184.216.34', 443))]):
        response = owner_client.post(URL, {'url': DESTINATION, 'event_types': ['invoice.paid']}, format='json')
    assert response.status_code == 201
    other = Organization.objects.create(owner=organization.owner, name='Other')
    event = record_event(organization.pk, 'invoice.paid', {'invoice_id': 2})
    record_event(other.pk, 'invoice.paid', {'invoice_id': 3})
    record_event(organization.pk, 'payment.failed', {'invoice_id': 4})
    prepare()
    prepare()
    assert list(deliveries().values_list('event_id', flat=True)) == [event.event_id]
    with pytest.raises(RuntimeError), transaction.atomic():
        record_event(organization.pk, 'invoice.paid', {'invoice_id': 5})
        raise RuntimeError('rollback')
    prepare()
    assert deliveries().count() == 1


def test_signed_delivery_uses_existing_envelope_and_stable_ids(organization, endpoint):
    event = record_event(organization.pk, 'invoice.paid', {'invoice_id': 42, 'currency': 'USD', 'total': '19.99'})
    prepare()
    delivery = deliveries().get()
    with patch('webhooks.services.send', return_value=204) as send:
        deliver(delivery)
        deliver(delivery)
    send.assert_called_once()
    url, body, headers = send.call_args.args[:3]
    assert url == DESTINATION
    envelope = json.loads(body)
    assert envelope == {
        'event_id': str(event.event_id), 'event_type': event.event_type, 'schema_version': 1,
        'organization_id': organization.pk, 'occurred_at': event.occurred_at.isoformat(), 'payload': event.payload,
    }
    timestamp, digest = headers['X-Webhook-Signature'].split(',')
    assert timestamp.startswith('t=') and digest.startswith('v1=')
    expected = hmac.new(endpoint['signing_secret'].encode(), timestamp[2:].encode() + b'.' + body, hashlib.sha256).hexdigest()
    assert hmac.compare_digest(digest[3:], expected)
    assert headers['X-Webhook-Id'] == str(delivery.pk)
    assert headers['X-Webhook-Event-Id'] == str(event.event_id)
    assert headers['Content-Type'] == 'application/json'
    assert delivery.status == 'succeeded' and delivery.attempts == 1


def test_failed_delivery_retries_with_same_body_and_bounded_attempts(organization, endpoint, settings):
    settings.WEBHOOK_MAX_ATTEMPTS = 2
    record_event(organization.pk, 'invoice.paid', {'invoice_id': 1})
    prepare()
    delivery = deliveries().get()
    with patch('webhooks.services.send', side_effect=[503, 503]) as send:
        deliver(delivery)
        assert delivery.status == 'pending' and delivery.next_attempt_at > timezone.now()
        deliver(delivery)
        assert send.call_count == 1
        deliveries().filter(pk=delivery.pk).update(next_attempt_at=timezone.now() - timedelta(seconds=1))
        deliver(delivery)
    first, second = send.call_args_list
    assert first.args[1] == second.args[1]
    assert first.args[2]['X-Webhook-Id'] == second.args[2]['X-Webhook-Id']
    assert delivery.status == 'failed' and delivery.attempts == 2


def test_recovery_is_independent_of_analytics_and_outbox_publication(organization, endpoint):
    event = record_event(organization.pk, 'invoice.paid', {'invoice_id': 1})
    OutboxMessage.objects.filter(pk=event.pk).update(published_at=timezone.now())
    prepare()
    delivery = deliveries().get()
    with patch('webhooks.services.send', side_effect=TimeoutError('private response must not be stored')):
        deliver(delivery)
    deliveries().filter(pk=delivery.pk).update(next_attempt_at=timezone.now() - timedelta(seconds=1))
    with patch('webhooks.services.send', return_value=200):
        deliver(delivery)
    assert delivery.status == 'succeeded' and delivery.attempts == 2
    event.refresh_from_db()
    assert event.attempts == 0


def test_log_and_replay_are_scoped_and_replay_keeps_identity(organization, endpoint, owner_client):
    record_event(organization.pk, 'invoice.paid', {'invoice_id': 1})
    prepare()
    delivery = deliveries().get()
    with patch('webhooks.services.send', return_value=204):
        deliver(delivery)
    _, key = ApiKey.create_for_organization(organization, scope='read')
    reader = APIClient()
    reader.credentials(HTTP_AUTHORIZATION=f'Bearer {key}')
    log = reader.get(LOG, {'page_size': 1})
    assert log.status_code == 200 and log.json()['results'][0]['event_id'] == str(delivery.event_id)
    assert 'signing_secret' not in json.dumps(log.json())
    replay = f'{LOG}{delivery.pk}/replay/'
    assert reader.post(replay, {}, format='json').status_code == 403
    assert owner_client.post(replay, {}, format='json').status_code == 200
    assert owner_client.post(replay, {}, format='json').status_code == 409
    delivery.refresh_from_db()
    assert delivery.status == 'pending'
    with patch('webhooks.services.send', return_value=200) as send:
        deliver(delivery)
    assert send.call_args.args[2]['X-Webhook-Id'] == str(delivery.pk)
    other = Organization.objects.create(owner=organization.owner, name='Other')
    OrganizationMembership.objects.create(organization=other, user=other.owner, role='owner')
    owner_client.credentials(HTTP_X_ORGANIZATION_ID=str(other.pk))
    assert owner_client.get(f'{LOG}{delivery.pk}/').status_code == 404
    assert owner_client.post(replay, {}, format='json').status_code == 404


def test_retention_preserves_unfinished_work_and_prunes_terminal_logs(organization, endpoint, settings):
    from webhooks.tasks import prune_deliveries
    settings.WEBHOOK_DELIVERY_RETENTION_DAYS = 7
    event = record_event(organization.pk, 'invoice.paid', {'invoice_id': 1})
    old = timezone.now() - timedelta(days=8)
    OutboxMessage.objects.filter(pk=event.pk).update(published_at=old)
    prune_outbox()
    assert OutboxMessage.objects.filter(pk=event.pk).exists()
    prepare()
    pending = deliveries().get()
    prune_deliveries()
    assert deliveries().filter(pk=pending.pk).exists()
    with patch('webhooks.services.send', return_value=200):
        deliver(pending)
    deliveries().filter(pk=pending.pk).update(completed_at=old)
    prune_deliveries()
    assert not deliveries().exists()
    prepare()
    assert not deliveries().exists()
    prune_outbox()
    assert not OutboxMessage.objects.filter(pk=event.pk).exists()


@pytest.mark.parametrize('url', [
    'http://receiver.example/hooks', 'https://localhost/hooks', 'https://127.0.0.1/hooks',
    'https://[::1]/hooks', 'https://user:pass@receiver.example/hooks',
    'https://receiver.example/hooks#fragment',
])
def test_non_public_or_ambiguous_destinations_are_rejected(owner_client, url):
    response = owner_client.post(URL, {'url': url, 'event_types': ['invoice.paid']}, format='json')
    assert response.status_code == 400


def test_destination_is_revalidated_before_connecting():
    from webhooks.transport import send
    with patch('socket.getaddrinfo', return_value=[(2, 1, 6, '', ('127.0.0.1', 443))]), patch('socket.create_connection') as connect:
        with pytest.raises(ValueError):
            send(DESTINATION, b'{}', {'Content-Type': 'application/json'})
    connect.assert_not_called()


def test_disabled_endpoint_stops_delivery_and_replay(organization, endpoint, owner_client):
    record_event(organization.pk, 'invoice.paid', {'invoice_id': 1})
    prepare()
    delivery = deliveries().get()
    assert owner_client.patch(f"{URL}{endpoint['id']}/", {'enabled': False}, format='json').status_code == 200
    with patch('webhooks.services.send') as send:
        deliver(delivery)
    send.assert_not_called()
    assert owner_client.post(f'{LOG}{delivery.pk}/replay/', {}, format='json').status_code == 409


@pytest.mark.django_db(transaction=True)
def test_concurrent_workers_claim_one_delivery_and_recover_expired_lease(organization, endpoint):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from django.db import close_old_connections
    from webhooks.tasks import deliver_webhook

    record_event(organization.pk, 'invoice.paid', {'invoice_id': 1})
    prepare()
    delivery = deliveries().get()
    entered, release = Event(), Event()

    def send(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return 200

    def run():
        try:
            deliver_webhook(str(delivery.pk))
        finally:
            close_old_connections()

    with patch('webhooks.services.send', side_effect=send) as sender, ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(run)
        try:
            assert entered.wait(5)
            pool.submit(run).result(timeout=3)
        finally:
            release.set()
        first.result(timeout=3)
    sender.assert_called_once()
    delivery.refresh_from_db()
    assert delivery.status == 'succeeded'
    deliveries().filter(pk=delivery.pk).update(status='in_flight', locked_until=timezone.now() - timedelta(seconds=1))
    with patch('webhooks.services.send', return_value=200):
        run()
    delivery.refresh_from_db()
    assert delivery.status == 'succeeded'
