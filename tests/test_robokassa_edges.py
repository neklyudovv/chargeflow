from datetime import datetime, timedelta, timezone
from decimal import Decimal
from urllib.parse import parse_qs

import pytest
from django.core.exceptions import ValidationError
from django.utils import timezone as django_timezone
from rest_framework.test import APIClient

from accounts.models import Customer, Organization
from events.models import OutboxMessage
from invoices.domain.models import InvoiceStatus
from payments.application.services import PaymentService
from payments.domain.models import PaymentAttempt, PaymentStatus
from subscriptions.application.entitlements import customer_entitlement
from subscriptions.application.services import SubscriptionError, SubscriptionService
from subscriptions.domain.models import Subscription, SubscriptionStatus
from tests.test_robokassa_acceptance import (
    checkout, checkout_fields, confirmation, notify, parent, project_client, shop,
)

pytestmark = pytest.mark.django_db(transaction=True)


def test_late_first_confirmation_reanchors_original_day_and_price(parent, organization, shop):
    sub = parent.invoice.subscription
    prior = django_timezone.now() - timedelta(hours=49)
    Subscription.objects.filter(pk=sub.pk).update(current_period_start=prior, current_period_end=prior + timedelta(days=1), pending_interval="day")
    parent.invoice.refresh_from_db()
    fields = checkout_fields(organization, parent)
    sub.plan.interval = "year"
    sub.plan.price = "999.00"
    sub.plan.save()
    start = django_timezone.now()
    assert notify(confirmation(fields, shop.ROBOKASSA_PASSWORD_2)).status_code == 200
    sub.refresh_from_db()
    parent.invoice.refresh_from_db()
    assert start <= sub.current_period_start <= django_timezone.now()
    assert sub.current_period_end - sub.current_period_start == timedelta(days=1)
    assert (parent.invoice.period_start, parent.invoice.period_end) == (sub.current_period_start, sub.current_period_end)
    assert sub.recognized_mrr == Decimal("19.9900")
    assert parent.invoice.total == Decimal("19.99")
    assert customer_entitlement(sub.customer)["active"]
    assert notify(confirmation(fields, shop.ROBOKASSA_PASSWORD_2)).status_code == 200
    sub.refresh_from_db()
    assert sub.current_period_start == parent.invoice.period_start
    assert PaymentAttempt.objects.filter(invoice__subscription=sub).count() == 1
    assert OutboxMessage.objects.filter(event_type="subscription.activated", payload__subscription_id=sub.pk).count() == 1


def test_month_end_confirmation_and_trial_pending_state(plan, customer, organization, shop, monkeypatch):
    plan.currency = "RUB"
    plan.trial_period_days = 7
    plan.save()
    sub = SubscriptionService.create(customer, plan)
    assert customer_entitlement(customer)["reason"] == "trial"
    SubscriptionService.activate(sub)
    sub.refresh_from_db()
    assert sub.status == SubscriptionStatus.PAYMENT_PENDING
    assert customer_entitlement(customer)["reason"] == "payment_pending"
    assert OutboxMessage.objects.filter(event_type="subscription.payment_pending", payload__subscription_id=sub.pk).count() == 1
    assert not OutboxMessage.objects.filter(event_type="subscription.activated", payload__subscription_id=sub.pk).exists()
    payment = sub.invoices.get().payment_attempts.get()
    fields = checkout_fields(organization, payment)
    instant = datetime(2027, 1, 31, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr("django.utils.timezone.now", lambda: instant)
    assert notify(confirmation(fields, shop.ROBOKASSA_PASSWORD_2)).status_code == 200
    sub.refresh_from_db()
    payment.invoice.refresh_from_db()
    assert sub.current_period_start == instant
    assert sub.current_period_end == datetime(2027, 2, 28, 12, 0, tzinfo=timezone.utc)
    assert sub.billing_anchor_day == 31
    assert payment.invoice.period_start == instant


@pytest.mark.parametrize("price,currency", [("0.00", "RUB"), ("1.00", "USD")])
def test_unsupported_plan_is_rejected_before_subscription(plan, customer, shop, price, currency):
    plan.price = price
    plan.currency = currency
    plan.save()
    with pytest.raises(SubscriptionError):
        SubscriptionService.create(customer, plan)
    assert not Subscription.objects.exists()
    assert not PaymentAttempt.objects.exists()


def test_invalid_result_never_returns_500_for_non_ascii_binding(parent, organization, shop):
    fields = checkout_fields(organization, parent)
    result = confirmation(fields, shop.ROBOKASSA_PASSWORD_2)
    result["Shp_cf"] = "☃"
    assert notify(result).status_code == 400
    parent.refresh_from_db()
    assert parent.status == PaymentStatus.PENDING


def test_text_plain_result_negotiation(parent, organization, shop):
    from urllib.parse import urlencode

    fields = checkout_fields(organization, parent)
    result = confirmation(fields, shop.ROBOKASSA_PASSWORD_2)
    response = APIClient().post(
        "/api/v1/webhooks/robokassa/result/", urlencode(result),
        content_type="application/x-www-form-urlencoded", HTTP_ACCEPT="text/plain",
    )
    assert response.status_code == 200
    assert response.content == f"OK{parent.pk}".encode()
    assert response["Content-Type"].startswith("text/plain")


def test_live_project_restriction_prevents_initiation_and_callback(parent, organization, shop, plan, customer):
    original_fields = checkout_fields(organization, parent)
    other = Organization.objects.create(owner=organization.owner, name="Other")
    shop.ROBOKASSA_PROJECT_ID = other.pk
    assert checkout(project_client(organization), parent).status_code == 400
    assert notify(confirmation(original_fields, shop.ROBOKASSA_PASSWORD_2)).status_code == 400
    forbidden_plan = type(plan).objects.create(organization=organization, name="Another", currency="RUB", price="3.00")
    with pytest.raises(SubscriptionError):
        SubscriptionService.create(customer, forbidden_plan)
    parent.refresh_from_db()
    assert parent.status == PaymentStatus.PENDING

    other_customer = Customer.objects.create(organization=other, email="other@example.com")
    other_plan = type(plan).objects.create(organization=other, name="RUB", currency="RUB", price="3.00")
    shop.ROBOKASSA_TEST_MODE = False
    shop.DEBUG = False
    with pytest.raises(SubscriptionError):
        SubscriptionService.create(other_customer, other_plan)
    shop.DEBUG = True
    allowed = SubscriptionService.create(other_customer, other_plan)
    assert allowed.payment_provider == "robokassa"
    assert allowed.payment_merchant == shop.ROBOKASSA_MERCHANT_LOGIN
    assert not allowed.payment_test_mode


def test_snapshot_cannot_be_changed_and_mismatched_environment_pauses(parent, organization, shop):
    sub = parent.invoice.subscription
    sub.payment_merchant = "another-shop"
    with pytest.raises(ValidationError):
        sub.save()
    fields = checkout_fields(organization, parent)
    shop.PAYMENT_PROVIDER = "mock"
    assert checkout(project_client(organization), parent).status_code == 200
    shop.ROBOKASSA_TEST_MODE = False
    assert checkout(project_client(organization), parent).status_code == 400
    assert notify(confirmation(fields, shop.ROBOKASSA_PASSWORD_2)).status_code == 400
    parent.refresh_from_db()
    assert parent.status == PaymentStatus.PENDING


def state_xml(payment, state, *, binding=None, amount=None, currency="RUB"):
    binding = payment.provider_idempotency_key if binding is None else binding
    amount = str(payment.amount) if amount is None else amount
    return f'''<OperationStateResponse xmlns="http://merchant.roboxchange.com/WebService/">
    <Result><Code>0</Code></Result><State><Code>{state}</Code></State>
    <Info><OutSum>{amount}</OutSum><OutCurrLabel>{currency}</OutCurrLabel></Info>
    <UserFields><Field><Name>Shp_cf</Name><Value>{binding}</Value></Field></UserFields>
    </OperationStateResponse>'''.encode()


@pytest.mark.parametrize("state,expected", [("5", "pending"), ("10", "failed"), ("20", "pending"), ("50", "pending"), ("60", "failed"), ("80", "pending"), ("100", "success"), ("999", "pending")])
def test_live_poll_only_settles_correlated_terminal_states(parent, shop, monkeypatch, state, expected):
    from payments.infrastructure import robokassa

    sub = parent.invoice.subscription
    Subscription.objects.filter(pk=sub.pk).update(payment_test_mode=False)
    shop.ROBOKASSA_TEST_MODE = False
    shop.ROBOKASSA_PROJECT_ID = sub.organization_id
    checkout_fields(sub.organization, parent)
    monkeypatch.setattr(robokassa, "post_form", lambda path, fields: state_xml(parent, state))
    PaymentService.recover_pending(parent.pk)
    parent.refresh_from_db()
    assert parent.status == expected


@pytest.mark.parametrize("alter", ["binding", "amount", "currency"])
def test_live_poll_rejects_mismatched_provider_evidence(parent, shop, monkeypatch, alter):
    from payments.infrastructure import robokassa

    sub = parent.invoice.subscription
    Subscription.objects.filter(pk=sub.pk).update(payment_test_mode=False)
    shop.ROBOKASSA_TEST_MODE = False
    shop.ROBOKASSA_PROJECT_ID = sub.organization_id
    checkout_fields(sub.organization, parent)
    values = {"binding": "0" * 32, "amount": "0.01", "currency": "USD"}
    monkeypatch.setattr(robokassa, "post_form", lambda path, fields: state_xml(parent, "100", **{alter: values[alter]}))
    PaymentService.recover_pending(parent.pk)
    parent.refresh_from_db()
    assert parent.status == PaymentStatus.PENDING


def test_first_failure_then_success_reanchors_and_recognizes_once(parent, organization, shop, monkeypatch):
    from payments.infrastructure import robokassa

    sub = parent.invoice.subscription
    Subscription.objects.filter(pk=sub.pk).update(payment_test_mode=False)
    shop.ROBOKASSA_TEST_MODE = False
    shop.ROBOKASSA_PROJECT_ID = sub.organization_id
    checkout_fields(sub.organization, parent)
    monkeypatch.setattr(robokassa, "post_form", lambda path, fields: state_xml(parent, "10"))
    PaymentService.recover_pending(parent.pk)
    sub.refresh_from_db()
    assert sub.status == SubscriptionStatus.OVERDUE
    assert sub.recognized_mrr is None
    parent.invoice.refresh_from_db()
    assert parent.invoice.first_failed_at is not None
    parent.refresh_from_db()
    callback = {"OutSum": "19.99", "InvId": str(parent.pk), "Shp_cf": parent.provider_idempotency_key}
    callback["SignatureValue"] = robokassa.digest("19.99", str(parent.pk), shop.ROBOKASSA_PASSWORD_2, f"Shp_cf={parent.provider_idempotency_key}")
    assert notify(callback).status_code == 200
    sub.refresh_from_db()
    assert sub.status == SubscriptionStatus.ACTIVE
    assert sub.recognized_mrr == Decimal("19.9900")
    assert OutboxMessage.objects.filter(event_type="subscription.activated", payload__subscription_id=sub.pk).count() == 1


def test_actual_wire_uses_documented_recurring_invoice_id(monkeypatch):
    from payments.infrastructure import robokassa

    captured = {}

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self, size):
            return b"OK4"

    class Opener:
        def open(self, request, timeout):
            captured.update(parse_qs(request.data.decode()))
            return Response()

    monkeypatch.setattr(robokassa, "build_opener", lambda *args: Opener())
    robokassa.post_form(robokassa.RECURRING_PATH, {"InvId": "4", "PreviousInvoiceID": "3"})
    assert captured == {"InvoiceID": ["4"], "PreviousInvoiceID": ["3"]}


def test_canceled_dispatched_child_is_polled_but_never_resubmitted(parent, organization, shop, monkeypatch):
    from payments.infrastructure import robokassa

    sub = parent.invoice.subscription
    Subscription.objects.filter(pk=sub.pk).update(payment_test_mode=False)
    shop.ROBOKASSA_TEST_MODE = False
    shop.ROBOKASSA_PROJECT_ID = sub.organization_id
    fields = checkout_fields(organization, parent)
    assert notify(confirmation(fields, shop.ROBOKASSA_PASSWORD_2)).status_code == 200
    due = django_timezone.now() - timedelta(seconds=1)
    Subscription.objects.filter(pk=sub.pk).update(current_period_start=due - timedelta(days=30), current_period_end=due)
    calls = []

    def transport(path, fields):
        calls.append(path)
        if path == robokassa.RECURRING_PATH:
            raise TimeoutError("lost response")
        child = PaymentAttempt.objects.exclude(pk=parent.pk).get(invoice__subscription=sub)
        return state_xml(child, "100")

    monkeypatch.setattr(robokassa, "post_form", transport)
    SubscriptionService.renew(sub)
    child = PaymentAttempt.objects.exclude(pk=parent.pk).get(invoice__subscription=sub)
    assert calls == [robokassa.RECURRING_PATH]
    SubscriptionService.cancel(sub)
    PaymentService.recover_pending(child.pk)
    child.refresh_from_db()
    child.invoice.refresh_from_db()
    assert calls == [robokassa.RECURRING_PATH, robokassa.STATE_PATH]
    assert child.needs_reconciliation
    assert child.status == PaymentStatus.PENDING
    assert child.invoice.status == InvoiceStatus.CANCELED


def test_pending_invoice_prevents_renewal(parent, shop):
    sub = parent.invoice.subscription
    due = django_timezone.now() - timedelta(days=1)
    Subscription.objects.filter(pk=sub.pk).update(current_period_end=due)
    with pytest.raises(SubscriptionError):
        SubscriptionService.renew(sub)
    assert PaymentAttempt.objects.filter(invoice__subscription=sub).count() == 1


def test_subscription_and_entitlement_events_match_public_contract(parent, shop):
    import json
    from pathlib import Path
    from jsonschema import Draft202012Validator

    schema = json.loads((Path(__file__).resolve().parents[1] / "contracts/events.v1.schema.json").read_text())
    validator = Draft202012Validator(schema)
    for event in OutboxMessage.objects.all():
        envelope = {
            "event_id": str(event.event_id), "event_type": event.event_type,
            "schema_version": event.schema_version, "organization_id": event.organization_id,
            "occurred_at": event.occurred_at.isoformat(), "payload": event.payload,
        }
        assert validator.is_valid(envelope), list(validator.iter_errors(envelope))


def test_nonpayment_process_roles_mask_payment_secrets():
    from pathlib import Path
    import yaml

    compose = yaml.safe_load((Path(__file__).resolve().parents[1] / "docker-compose.yml").read_text())
    for name in ("migrate", "webhook_worker", "notification_worker", "celery_beat"):
        env = compose["services"][name]["environment"]
        assert env["PAYMENT_PROVIDER"] == "mock"
        assert not env["ROBOKASSA_MERCHANT_LOGIN"]
        assert not env["ROBOKASSA_PROJECT_ID"]
        assert not env["ROBOKASSA_PASSWORD_1"]
        assert not env["ROBOKASSA_PASSWORD_2"]


@pytest.mark.parametrize(
    "values,valid",
    [
        ({"PAYMENT_PROVIDER": "robokassa"}, False),
        ({"PAYMENT_PROVIDER": "robokassa", "ROBOKASSA_MERCHANT_LOGIN": "shop", "ROBOKASSA_PASSWORD_1": "a", "ROBOKASSA_PASSWORD_2": "a"}, False),
        ({"PAYMENT_PROVIDER": "mock", "ROBOKASSA_MERCHANT_LOGIN": "shop", "ROBOKASSA_PASSWORD_1": "change-me-value", "ROBOKASSA_PASSWORD_2": "b"}, False),
        ({"PAYMENT_PROVIDER": "robokassa", "ROBOKASSA_MERCHANT_LOGIN": "shop", "ROBOKASSA_PASSWORD_1": "a", "ROBOKASSA_PASSWORD_2": "b", "ROBOKASSA_TEST_MODE": "False"}, False),
        ({"PAYMENT_PROVIDER": "robokassa", "ROBOKASSA_MERCHANT_LOGIN": "shop", "ROBOKASSA_PASSWORD_1": "a", "ROBOKASSA_PASSWORD_2": "b", "ROBOKASSA_TEST_MODE": "False", "ROBOKASSA_PROJECT_ID": "0"}, False),
        ({"PAYMENT_PROVIDER": "robokassa", "ROBOKASSA_MERCHANT_LOGIN": "shop", "ROBOKASSA_PASSWORD_1": "a", "ROBOKASSA_PASSWORD_2": "b", "ROBOKASSA_TEST_MODE": "False", "ROBOKASSA_PROJECT_ID": "1"}, True),
        ({"PAYMENT_PROVIDER": "mock", "ROBOKASSA_MERCHANT_LOGIN": "shop", "ROBOKASSA_PASSWORD_1": "a", "ROBOKASSA_PASSWORD_2": "b", "ROBOKASSA_TEST_MODE": "False", "ROBOKASSA_PROJECT_ID": "1"}, True),
    ],
)
def test_settings_validate_provider_configuration(values, valid):
    import os
    import subprocess
    import sys

    env = dict(os.environ)
    env.update(values)
    result = subprocess.run(
        [sys.executable, "-c", "import config.settings"],
        env=env, capture_output=True, text=True, timeout=15,
    )
    assert (result.returncode == 0) == valid


def test_initial_checkout_selects_bank_card_and_recurring_request_omits_it(parent, organization, shop):
    from payments.application.gateway import ChargeRequest
    from payments.infrastructure.robokassa import request_fields

    fields = checkout_fields(organization, parent)
    assert fields["IncCurrLabel"] == "BankCard"
    sub = parent.invoice.subscription
    child = ChargeRequest(
        amount=parent.amount, currency="RUB", provider_customer_id="",
        provider_payment_method_id="", idempotency_key=parent.provider_idempotency_key,
        payment_id=parent.pk + 1, parent_id=parent.pk,
        merchant=sub.payment_merchant, test_mode=sub.payment_test_mode,
        organization_id=sub.organization_id,
    )
    child_fields = request_fields(child)
    assert child_fields["PreviousInvoiceID"] == str(parent.pk)
    assert "IncCurrLabel" not in child_fields
    assert "Recurring" not in child_fields
