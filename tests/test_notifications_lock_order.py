import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from django.db import DatabaseError, close_old_connections, connection, transaction

from invoices.models import Invoice
from notifications.services import prepare_notifications
from payments.application.services import PaymentService
from subscriptions.models import Subscription


@pytest.mark.django_db(transaction=True)
def test_preparation_does_not_hold_invoice_while_waiting_for_billing_parent(subscription, invoice, settings):
    settings.NOTIFICATIONS_ENABLED = True
    subscription.transition_to('active')
    invoice.transition_to('issued')
    attempt, _ = PaymentService._prepare(invoice.pk)
    PaymentService.settle(attempt, False, {'status': 'declined'})
    started = Event()
    worker_pid = []

    def prepare():
        try:
            with connection.cursor() as cursor:
                cursor.execute('SELECT pg_backend_pid()')
                worker_pid.append(cursor.fetchone()[0])
                cursor.execute("SET statement_timeout = '5000ms'")
            started.set()
            return prepare_notifications()
        finally:
            close_old_connections()

    lock_error = None
    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            Subscription.objects.select_for_update().get(pk=subscription.pk)
            future = pool.submit(prepare)
            assert started.wait(2)
            observed = False
            for _ in range(75):
                if future.done():
                    observed = True
                    break
                with connection.cursor() as cursor:
                    cursor.execute('SELECT pg_stat_clear_snapshot()')
                    cursor.execute('SELECT wait_event_type FROM pg_stat_activity WHERE pid = %s', worker_pid)
                    state = cursor.fetchone()
                if state and state[0] == 'Lock':
                    observed = True
                    break
                time.sleep(0.02)
            assert observed
            try:
                with transaction.atomic():
                    Invoice.objects.select_for_update(nowait=True).get(pk=invoice.pk)
            except DatabaseError as exc:
                lock_error = exc
        future.result(timeout=5)

    assert lock_error is None, 'notification held invoice while billing held its subscription'
