from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core import mail
from django.db import transaction
from django.utils import timezone

from notifications.models import Notification
from notifications.services import deliver, prepare_notifications
from subscriptions.application.services import SubscriptionService
from subscriptions.models import Subscription

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def notification_settings(settings):
    settings.NOTIFICATIONS_ENABLED = True
    settings.EMAIL_BACKEND = 'django.core.mail.backends.locmem.EmailBackend'
    settings.DEFAULT_FROM_EMAIL = 'billing@company.invalid'


def test_pending_renewal_from_old_period_is_not_reused_for_current_period(subscription):
    subscription.transition_to('active')
    due = timezone.now() + timedelta(days=1)
    Subscription.objects.filter(pk=subscription.pk).update(current_period_end=due)
    prepare_notifications()
    stale = Notification.objects.get(subscription_id=subscription.pk)
    Subscription.objects.filter(pk=subscription.pk).update(current_period_end=due + timedelta(hours=1))
    prepare_notifications()

    for pk in Notification.objects.filter(subscription_id=subscription.pk).values_list('pk', flat=True):
        deliver(pk)

    stale.refresh_from_db()
    assert stale.status == 'failed'
    assert len(mail.outbox) == 1
    assert Notification.objects.filter(subscription_id=subscription.pk, status='sent').count() == 1


def test_delivery_refuses_outer_transaction_without_smtp(subscription, settings):
    settings.EMAIL_BACKEND = 'django.core.mail.backends.smtp.EmailBackend'
    SubscriptionService.cancel(subscription)
    prepare_notifications()
    row = Notification.objects.get(subscription_id=subscription.pk, kind='closed')

    with patch('django.core.mail.backends.smtp.EmailBackend.send_messages', return_value=1) as sender:
        with pytest.raises(RuntimeError, match='transaction'), transaction.atomic():
            deliver(row.pk)

    sender.assert_not_called()
    row.refresh_from_db()
    assert row.status == 'pending' and row.attempts == 0
