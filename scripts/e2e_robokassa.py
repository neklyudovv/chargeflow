"""Exercise Robokassa checkout, worker redelivery and delayed confirmation with a local provider fixture."""
import hashlib
import os
from datetime import timedelta
from decimal import Decimal
from queue import Queue
from unittest.mock import patch
from urllib.parse import parse_qsl, urlencode, urlsplit
from uuid import uuid4

import django
from cryptography.fernet import Fernet

os.environ.update(
    DJANGO_SETTINGS_MODULE="config.settings",
    PAYMENT_PROVIDER="robokassa",
    ROBOKASSA_MERCHANT_LOGIN="ci-shop",
    ROBOKASSA_PASSWORD_1="synthetic-request-secret",
    ROBOKASSA_PASSWORD_2="synthetic-result-secret",
    ROBOKASSA_TEST_MODE="True",
    ROBOKASSA_PROJECT_ID="",
    PAYMENT_CONNECTION_KEY=Fernet.generate_key().decode(),
)
django.setup()

from celery import current_task
from celery.contrib.testing.worker import start_worker
from celery.signals import task_postrun
from django.conf import settings
from django.db import connection
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import ApiKey, Customer, Organization, User
from config.celery import app
from events.models import OutboxMessage
from invoices.domain.models import InvoiceStatus
from payments.domain.models import PaymentStatus
from payments.connections import PaymentConnection
from payments.tasks import charge_invoice
from plans.models import Plan
from subscriptions.application.entitlements import customer_entitlement
from subscriptions.application.services import SubscriptionService
from subscriptions.domain.models import Subscription


def confirm(fields):
    result = {key: str(value) for key, value in fields.items() if key.startswith("Shp_")}
    result.update(OutSum=f"{Decimal(str(fields['OutSum'])):.6f}", InvId=str(fields["InvId"]))
    signed = [result["OutSum"], result["InvId"], settings.ROBOKASSA_PASSWORD_2]
    signed.extend(f"{key}={result[key]}" for key in sorted(result) if key.startswith("Shp_"))
    result["SignatureValue"] = hashlib.sha256(":".join(signed).encode()).hexdigest().upper()
    response = APIClient(HTTP_HOST="localhost").post(
        "/api/v1/webhooks/robokassa/result/", urlencode(result), content_type="application/x-www-form-urlencoded",
    )
    assert response.status_code == 200 and response.content == f"OK{result['InvId']}".encode()


def run():
    assert not app.conf.task_always_eager
    queue = f"robokassa-e2e-{uuid4().hex}"
    app.conf.update(CELERY_TASK_ROUTES={charge_invoice.name: {"queue": queue}})
    owner, _ = User.objects.get_or_create(email="robokassa-worker@fixtures.invalid")
    project = Organization.objects.create(owner=owner, name="Robokassa worker fixture")
    revision = PaymentConnection(organization=project, provider="robokassa", merchant_login="ci-shop", test_mode=True)
    revision.seal({"password_1": settings.ROBOKASSA_PASSWORD_1, "password_2": settings.ROBOKASSA_PASSWORD_2})
    revision.save()
    plan = Plan.objects.create(organization=project, name="Monthly", price="19.99", currency="RUB")
    customer = Customer.objects.create(organization=project, name="Customer", email="robokassa@fixtures.invalid")
    _, key = ApiKey.create_for_organization(project)
    client = APIClient(HTTP_HOST="localhost")
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {key}")
    submissions, completed = [], Queue()

    def lost_reply(path, fields):
        assert current_task.name == charge_invoice.name and not connection.in_atomic_block
        assert path == "/Merchant/Recurring"
        submissions.append(dict(fields))
        raise ConnectionResetError("synthetic response loss after provider acceptance")

    def finished(sender=None, **kwargs):
        if sender.name == charge_invoice.name:
            completed.put(kwargs["args"][0])

    task_postrun.connect(finished, weak=False)
    try:
        with patch("payments.infrastructure.robokassa.post_form", side_effect=lost_reply):
            with start_worker(app, pool="solo", queues=[queue], perform_ping_check=False):
                subscription = SubscriptionService.create(customer, plan)
                first = subscription.invoices.get()
                assert completed.get(timeout=60) == first.pk
                parent = first.payment_attempts.get()
                assert parent.status == PaymentStatus.PENDING and not customer_entitlement(customer)["active"]
                checkout = client.post(f"/api/v1/payment-attempts/{parent.pk}/checkout/", {}, format="json")
                assert checkout.status_code == 200
                confirm(dict(parse_qsl(urlsplit(checkout.json()["url"]).query)))
                assert customer_entitlement(customer)["active"]

                due = timezone.now() - timedelta(seconds=1)
                Subscription.objects.filter(pk=subscription.pk).update(
                    current_period_start=due - timedelta(days=30), current_period_end=due,
                )
                SubscriptionService.renew(subscription)
                renewal = subscription.invoices.exclude(pk=first.pk).get()
                assert completed.get(timeout=60) == renewal.pk
                assert len(submissions) == 1
                child = renewal.payment_attempts.get()
                assert child.status == PaymentStatus.PENDING
                assert int(submissions[0]["PreviousInvoiceID"]) == parent.pk
                assert int(submissions[0]["InvId"]) == child.pk

            with start_worker(app, pool="solo", queues=[queue], perform_ping_check=False):
                charge_invoice.delay(renewal.pk)
                assert completed.get(timeout=60) == renewal.pk
                assert len(submissions) == 1 and renewal.payment_attempts.count() == 1
                renewal.refresh_from_db()
                assert renewal.status == InvoiceStatus.ISSUED
                confirm(submissions[0])
                confirm(submissions[0])
                renewal.refresh_from_db()
                assert renewal.status == InvoiceStatus.PAID
                assert OutboxMessage.objects.filter(organization_id=project.pk, event_type="payment.succeeded").count() == 2
    finally:
        task_postrun.disconnect(finished)
    print("Robokassa checkout, recurring submission, worker restart and signed settlement passed")


if __name__ == "__main__":
    run()
