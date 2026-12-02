import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from unittest.mock import patch

import pytest
from django.apps import apps
from django.core import mail
from django.db import close_old_connections, connection, transaction
from django.utils import timezone

from events.models import OutboxMessage
from invoices.application.services import InvoiceService
from payments.application.services import PaymentService
from subscriptions.application.services import SubscriptionService
from subscriptions.domain.models import Subscription

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def notification_settings(settings):
    settings.NOTIFICATIONS_ENABLED = True
    settings.EMAIL_BACKEND = 'django.core.mail.backends.locmem.EmailBackend'
    settings.DEFAULT_FROM_EMAIL = 'billing@company.invalid'


def notifications():
    return apps.get_model('notifications', 'Notification').objects


def prepare():
    from notifications.services import prepare_notifications
    return prepare_notifications()


def deliver_all():
    from notifications.services import deliver
    for pk in notifications().filter(status='pending').values_list('pk', flat=True):
        deliver(pk)


def decline(invoice):
    attempt, _ = PaymentService._prepare(invoice.pk)
    PaymentService.settle(attempt, False, {'status': 'declined', 'private_token': 'never-email-this'})
    return attempt


@pytest.fixture
def active_invoice(subscription, invoice):
    subscription.transition_to('active')
    invoice.transition_to('issued')
    with patch('payments.tasks.charge_invoice.delay'):
        yield invoice


def test_first_failure_and_first_failed_retry_have_distinct_templates_once(active_invoice, customer):
    customer.email = 'customer@recipient.invalid'
    customer.save()
    decline(active_invoice)
    prepare()
    prepare()
    deliver_all()
    assert list(notifications().values_list('kind', flat=True)) == ['payment_failed']
    InvoiceService.reissue_for_retry(active_invoice)
    decline(active_invoice)
    prepare()
    deliver_all()
    InvoiceService.reissue_for_retry(active_invoice)
    decline(active_invoice)
    prepare()
    deliver_all()
    assert set(notifications().values_list('kind', flat=True)) == {'payment_failed', 'update_card'}
    assert len(mail.outbox) == 2
    assert all(message.to == [customer.email] for message in mail.outbox)
    assert mail.outbox[0].subject != mail.outbox[1].subject
    assert 'fail' in mail.outbox[0].body.lower()
    assert 'card' in mail.outbox[1].body.lower() and 'support' in mail.outbox[1].body.lower()
    assert 'never-email-this' not in str(mail.outbox[0].message()) + str(mail.outbox[1].message())


def test_renewal_window_and_retention_keep_one_message_per_period(subscription):
    from notifications.tasks import prune_notifications
    subscription.transition_to('active')
    now = timezone.now()
    Subscription.objects.filter(pk=subscription.pk).update(current_period_end=now + timedelta(days=4))
    prepare()
    assert not notifications().exists()
    due = now + timedelta(days=2)
    Subscription.objects.filter(pk=subscription.pk).update(current_period_end=due)
    prepare()
    prepare()
    deliver_all()
    assert notifications().get().kind == 'renewal_soon'
    assert len(mail.outbox) == 1 and 'renew' in mail.outbox[0].body.lower()
    notifications().update(completed_at=now - timedelta(days=8))
    prune_notifications()
    assert not notifications().exists()
    prepare()
    assert not notifications().exists()
    Subscription.objects.filter(pk=subscription.pk).update(current_period_end=due + timedelta(hours=1))
    prepare()
    deliver_all()
    assert len(mail.outbox) == 2


@pytest.mark.parametrize('status', ['trial', 'overdue', 'canceled', 'expired'])
def test_renewal_does_not_target_ineligible_subscriptions(subscription, status):
    if status != 'trial':
        subscription.transition_to('active')
        if status in ('overdue', 'canceled'):
            subscription.transition_to(status)
    end = timezone.now() + timedelta(days=2)
    if status == 'expired':
        end = timezone.now() - timedelta(seconds=1)
    Subscription.objects.filter(pk=subscription.pk).update(current_period_end=end)
    prepare()
    assert not notifications().filter(kind='renewal_soon').exists()


@pytest.mark.parametrize('reason', ['voluntary', 'non_payment'])
def test_committed_cancellation_sends_closed_once(subscription, reason):
    subscription.transition_to('active')
    SubscriptionService.cancel(subscription, reason=reason)
    prepare()
    prepare()
    deliver_all()
    deliver_all()
    row = notifications().get()
    assert row.kind == 'closed' and row.status == 'sent'
    assert len(mail.outbox) == 1 and 'clos' in mail.outbox[0].body.lower()


def test_billing_rollback_has_no_notification_or_smtp_effect(active_invoice):
    with patch('django.core.mail.backends.smtp.EmailBackend.send_messages') as sender:
        with pytest.raises(RuntimeError, match='rollback'), transaction.atomic():
            decline(active_invoice)
            prepare()
            raise RuntimeError('rollback')
    sender.assert_not_called()
    assert not notifications().exists()
    assert not OutboxMessage.objects.filter(event_type='invoice.failed').exists()
    active_invoice.refresh_from_db()
    assert active_invoice.status == 'issued'


def test_smtp_failure_does_not_undo_billing_or_retry_unknown(active_invoice, settings):
    from notifications.services import deliver
    settings.EMAIL_BACKEND = 'django.core.mail.backends.smtp.EmailBackend'
    decline(active_invoice)
    prepare()
    row = notifications().get(kind='payment_failed')
    with patch('django.core.mail.backends.smtp.EmailBackend.send_messages', side_effect=TimeoutError('private SMTP details')) as sender:
        deliver(row.pk)
        deliver(row.pk)
        prepare()
        deliver_all()
    row.refresh_from_db()
    active_invoice.refresh_from_db()
    active_invoice.subscription.refresh_from_db()
    sender.assert_called_once()
    assert row.status == 'unknown'
    assert active_invoice.status == 'failed' and active_invoice.subscription.status == 'overdue'
    assert active_invoice.payment_attempts.get().status == 'failed'
    assert 'private SMTP details' not in json.dumps(list(notifications().values()), default=str)


def test_terminal_pruning_preserves_pending_and_processed_event_dedup(active_invoice):
    from notifications.tasks import prune_notifications
    decline(active_invoice)
    prepare()
    notifications().update(created_at=timezone.now() - timedelta(days=8))
    prune_notifications()
    assert notifications().count() == 1
    deliver_all()
    notifications().update(completed_at=timezone.now() - timedelta(days=8))
    prune_notifications()
    assert not notifications().exists()
    prepare()
    deliver_all()
    assert not notifications().exists() and len(mail.outbox) == 1


def test_delivery_metadata_contains_no_address_body_or_provider_tokens(active_invoice, customer):
    decline(active_invoice)
    prepare()
    deliver_all()
    fields = {field.name for field in apps.get_model('notifications', 'Notification')._meta.fields}
    assert not fields.intersection({'email', 'recipient', 'subject', 'body', 'payload', 'last_error', 'error'})
    stored = json.dumps(list(notifications().values()), default=str)
    assert customer.email not in stored and customer.name not in stored and 'never-email-this' not in stored


def test_cross_project_event_cannot_mail_another_customer(active_invoice, organization):
    from accounts.models import Organization
    from events.services import record_event
    other = Organization.objects.create(owner=organization.owner, name='Other')
    record_event(other.pk, 'invoice.failed', {'invoice_id': active_invoice.pk, 'dunning_attempt': 0})
    prepare()
    deliver_all()
    assert not notifications().exists()
    assert not getattr(mail, 'outbox', [])


def test_concurrent_delivery_claim_commits_before_smtp(active_invoice, settings):
    from notifications.services import deliver
    settings.EMAIL_BACKEND = 'django.core.mail.backends.smtp.EmailBackend'
    decline(active_invoice)
    prepare()
    pk = notifications().get().pk
    entered, release = Event(), Event()

    def send(*args, **kwargs):
        assert not connection.in_atomic_block
        entered.set()
        assert release.wait(5)
        return 1

    def run():
        try:
            deliver(pk)
        finally:
            close_old_connections()

    with patch('django.core.mail.backends.smtp.EmailBackend.send_messages', side_effect=send) as sender, ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(run)
        try:
            assert entered.wait(5)
            pool.submit(run).result(timeout=3)
        finally:
            release.set()
        first.result(timeout=3)
    sender.assert_called_once()
    assert notifications().get().status == 'sent'


def test_disabled_notifications_do_not_prepare_or_send(active_invoice, settings):
    settings.NOTIFICATIONS_ENABLED = False
    decline(active_invoice)
    prepare()
    deliver_all()
    assert not notifications().exists()
    assert not getattr(mail, 'outbox', [])
