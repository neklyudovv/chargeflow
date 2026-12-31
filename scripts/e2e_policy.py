import os
import subprocess
import sys
import time
from datetime import timedelta
from pathlib import Path

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
django.setup()

from accounts.models import Customer, Organization, User  # noqa: E402
from events.models import AnalyticsFact, OutboxMessage  # noqa: E402
from invoices.domain.models import Invoice, InvoiceStatus  # noqa: E402
from invoices.tasks import run_dunning  # noqa: E402
from payments.connections import replace_connection  # noqa: E402
from payments.domain.models import MockChargeReceipt, PaymentStatus  # noqa: E402
from plans.models import Plan  # noqa: E402
from subscriptions.application.services import SubscriptionService  # noqa: E402
from subscriptions.domain.models import SubscriptionStatus  # noqa: E402
from django.utils import timezone  # noqa: E402


def wait_for(predicate, message):
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(1)
    raise RuntimeError(message)


user = User(email="dunning@fixtures.invalid")
user.set_password("synthetic-dunning-password")
user.save()
organization = Organization.objects.create(owner=user, name="Dunning worker proof")
replace_connection(organization, {"provider": "mock", "test_mode": True})
plan = Plan.objects.create(organization=organization, name="Dunning", price="13.00", currency="USD")
customer = Customer.objects.create(
    organization=organization,
    email="dunning-customer@fixtures.invalid",
    name="Dunning Customer",
    provider_customer_id="synthetic-provider-customer",
    provider_payment_method_id="synthetic-provider-payment-method",
)
subscription = SubscriptionService.create(customer, plan)
invoice = Invoice.objects.get(subscription=subscription)


def initial_failure_settled():
    invoice.refresh_from_db()
    subscription.refresh_from_db()
    return (
        invoice.status == InvoiceStatus.FAILED
        and invoice.attempt_count == 1
        and subscription.status == SubscriptionStatus.OVERDUE
    )


wait_for(initial_failure_settled, "initial worker decline did not settle")
first_failed_at = invoice.first_failed_at

for attempt_count, retry_day in enumerate((1, 3, 7), start=1):
    invoice.refresh_from_db()
    assert invoice.next_retry_at == first_failed_at + timedelta(days=retry_day)
    Invoice.objects.filter(pk=invoice.pk).update(next_retry_at=timezone.now() - timedelta(seconds=1))
    run_dunning.delay()
    expected_count = attempt_count + 1

    def retry_settled():
        invoice.refresh_from_db()
        subscription.refresh_from_db()
        if retry_day == 7:
            return (
                invoice.status == InvoiceStatus.OVERDUE
                and invoice.attempt_count == expected_count
                and subscription.status == SubscriptionStatus.CANCELED
            )
        return (
            invoice.status == InvoiceStatus.FAILED
            and invoice.attempt_count == expected_count
            and subscription.status == SubscriptionStatus.OVERDUE
        )

    wait_for(retry_settled, f"day-{retry_day} worker decline did not settle")

assert subscription.canceled_reason == "non_payment"
attempts = list(invoice.payment_attempts.order_by("pk"))
assert len(attempts) == 4
assert all(attempt.status == PaymentStatus.FAILED for attempt in attempts)
provider_keys = [attempt.provider_idempotency_key for attempt in attempts]
assert len(provider_keys) == len(set(provider_keys)) == 4
assert MockChargeReceipt.objects.filter(provider_idempotency_key__in=provider_keys).count() == 4

run_dunning.delay()
time.sleep(5)
invoice.refresh_from_db()
assert invoice.payment_attempts.count() == 4
assert MockChargeReceipt.objects.filter(provider_idempotency_key__in=provider_keys).count() == 4

fact_ids = list(AnalyticsFact.objects.filter(organization_id=organization.pk).values_list("event_id", flat=True))
outbox_ids = list(OutboxMessage.objects.filter(organization_id=organization.pk).values_list("event_id", flat=True))
assert fact_ids and len(fact_ids) == len(set(fact_ids))
assert len(outbox_ids) == len(set(outbox_ids))
assert set(fact_ids) == set(outbox_ids)
print("real worker 1/3/7 policy passed with synthetic database deadlines; seven wall-clock days were not waited")

subprocess.run([sys.executable, str(Path(__file__).with_name("e2e_robokassa.py"))], check=True)
