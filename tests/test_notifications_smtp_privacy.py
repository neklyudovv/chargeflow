import smtplib
import traceback
from unittest.mock import patch

import pytest
from django.db import OperationalError
from django.db.models import QuerySet

from notifications.models import Notification
from notifications.services import deliver, prepare_notifications
from subscriptions.application.services import SubscriptionService


@pytest.mark.django_db(transaction=True)
def test_retry_persistence_error_cannot_log_private_smtp_response(subscription, settings):
    settings.NOTIFICATIONS_ENABLED = True
    settings.EMAIL_BACKEND = 'django.core.mail.backends.smtp.EmailBackend'
    settings.DEFAULT_FROM_EMAIL = 'billing@company.invalid'
    SubscriptionService.cancel(subscription)
    prepare_notifications()
    row = Notification.objects.get(subscription_id=subscription.pk, kind='closed')
    refusal = smtplib.SMTPRecipientsRefused({
        'private-fixture@recipient.invalid': (451, b'private fixture SMTP response'),
    })

    with patch('django.core.mail.backends.smtp.EmailBackend.send_messages', side_effect=refusal):
        with patch.object(QuerySet, 'update', side_effect=OperationalError('synthetic completion failure')):
            with pytest.raises(OperationalError) as failure:
                deliver(row.pk)

    worker_traceback = ''.join(traceback.format_exception(failure.value))
    assert 'private-fixture@recipient.invalid' not in worker_traceback
    assert 'private fixture SMTP response' not in worker_traceback
