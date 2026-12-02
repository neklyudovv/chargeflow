import smtplib
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from notifications.models import Notification
from notifications.services import deliver, prepare_notifications
from notifications.tasks import sweep_notifications
from subscriptions.application.services import SubscriptionService

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def notice(subscription, settings):
    settings.NOTIFICATIONS_ENABLED = True
    settings.EMAIL_BACKEND = 'django.core.mail.backends.smtp.EmailBackend'
    settings.DEFAULT_FROM_EMAIL = 'billing@company.invalid'
    SubscriptionService.cancel(subscription)
    prepare_notifications()
    return Notification.objects.get(subscription_id=subscription.pk, kind='closed')


def negative(stage, code):
    if stage == 'rcpt':
        return smtplib.SMTPRecipientsRefused({'customer@recipient.invalid': (code, b'fixture rejection')})
    if stage == 'mail':
        return smtplib.SMTPSenderRefused(code, b'fixture rejection', 'billing@company.invalid')
    error = {
        'connect': smtplib.SMTPConnectError,
        'helo': smtplib.SMTPHeloError,
        'auth': smtplib.SMTPAuthenticationError,
        'data': smtplib.SMTPDataError,
    }[stage]
    return error(code, b'fixture rejection')


@pytest.mark.parametrize('stage', ['connect', 'helo', 'auth', 'mail', 'rcpt', 'data'])
def test_unequivocal_transient_negative_retries_only_when_due(notice, stage):
    with patch('django.core.mail.backends.smtp.EmailBackend.send_messages', side_effect=[negative(stage, 451), 1]) as sender:
        deliver(notice.pk)
        notice.refresh_from_db()
        assert notice.status == 'pending' and notice.attempts == 1
        assert notice.completed_at is None and notice.next_attempt_at > timezone.now()
        deliver(notice.pk)
        assert sender.call_count == 1
        Notification.objects.filter(pk=notice.pk).update(next_attempt_at=timezone.now() - timedelta(seconds=1))
        deliver(notice.pk)
        deliver(notice.pk)
    notice.refresh_from_db()
    assert notice.status == 'sent' and notice.attempts == 2
    assert sender.call_count == 2


@pytest.mark.parametrize('stage', ['connect', 'helo', 'auth', 'mail', 'rcpt', 'data'])
def test_unequivocal_permanent_negative_is_terminal_failed(notice, stage):
    with patch('django.core.mail.backends.smtp.EmailBackend.send_messages', side_effect=negative(stage, 550)) as sender:
        deliver(notice.pk)
        deliver(notice.pk)
        prepare_notifications()
        deliver(notice.pk)
    notice.refresh_from_db()
    assert notice.status == 'failed' and notice.attempts == 1
    assert notice.completed_at is not None
    sender.assert_called_once()


def test_transient_negatives_exhaust_a_bounded_attempt_budget(notice, settings):
    settings.NOTIFICATION_MAX_ATTEMPTS = 3
    with patch('django.core.mail.backends.smtp.EmailBackend.send_messages', side_effect=negative('data', 451)) as sender:
        for number in range(3):
            deliver(notice.pk)
            notice.refresh_from_db()
            assert notice.status == ('failed' if number == 2 else 'pending')
            if number < 2:
                Notification.objects.filter(pk=notice.pk).update(next_attempt_at=timezone.now() - timedelta(seconds=1))
        deliver(notice.pk)
    assert notice.attempts == 3 and notice.completed_at is not None
    assert sender.call_count == 3


@pytest.mark.parametrize('error', [
    smtplib.SMTPServerDisconnected('fixture lost acknowledgement'),
    smtplib.SMTPResponseException(500, b'parser error does not prove message rejection'),
])
def test_uncertain_transport_or_parser_outcome_is_unknown_without_retry(notice, error):
    with patch('django.core.mail.backends.smtp.EmailBackend.send_messages', side_effect=error) as sender:
        deliver(notice.pk)
        prepare_notifications()
        deliver(notice.pk)
    notice.refresh_from_db()
    assert notice.status == 'unknown' and notice.attempts == 1
    sender.assert_called_once()


def test_sweeper_does_not_enqueue_a_future_transient_retry(notice):
    with patch('django.core.mail.backends.smtp.EmailBackend.send_messages', side_effect=negative('data', 451)):
        deliver(notice.pk)
    notice.refresh_from_db()
    assert notice.status == 'pending'
    with patch('notifications.tasks.deliver_notification.delay') as enqueue:
        sweep_notifications()
    enqueue.assert_not_called()
    Notification.objects.filter(pk=notice.pk).update(next_attempt_at=timezone.now() - timedelta(seconds=1))
    with patch('notifications.tasks.deliver_notification.delay') as enqueue:
        sweep_notifications()
    enqueue.assert_called_once()
