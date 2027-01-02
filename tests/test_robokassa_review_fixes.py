import pytest
from rest_framework.test import APIClient

from events.models import OutboxMessage
from payments.application.services import PaymentService
from payments.domain.models import PaymentStatus
from subscriptions.application.services import SubscriptionService
from subscriptions.domain.models import Subscription, SubscriptionStatus
from tests.test_robokassa_acceptance import checkout_fields, parent, project_client, shop
from tests.test_robokassa_edges import state_xml

pytestmark = pytest.mark.django_db(transaction=True)


def live(parent, shop):
    sub = parent.invoice.subscription
    Subscription.objects.filter(pk=sub.pk).update(payment_test_mode=False)
    shop.ROBOKASSA_TEST_MODE = False
    shop.ROBOKASSA_PROJECT_ID = sub.organization_id
    return sub


def test_unrequested_canceled_parent_is_not_polled(parent, shop, monkeypatch):
    from payments.infrastructure import robokassa

    sub = live(parent, shop)
    calls = []
    monkeypatch.setattr(robokassa, "post_form", lambda *args: calls.append(args))
    SubscriptionService.cancel(sub)
    PaymentService.recover_pending(parent.pk)
    assert calls == []


def test_unpaid_pending_subscription_cannot_be_activated(parent):
    sub = parent.invoice.subscription
    SubscriptionService.reactivate(sub)
    sub.refresh_from_db()
    assert sub.status == SubscriptionStatus.PAYMENT_PENDING
    assert sub.recognized_mrr is None


def test_robokassa_does_not_store_customer_tokens(plan, customer, shop):
    customer.provider_customer_id = "unrelated-customer"
    customer.provider_payment_method_id = "unrelated-method"
    customer.save()
    plan.currency = "RUB"
    plan.save()
    sub = SubscriptionService.create(customer, plan)
    attempt = sub.invoices.get().payment_attempts.get()
    assert attempt.provider_customer_id == ""
    assert attempt.provider_payment_method_id == ""


@pytest.mark.parametrize("part", ["currency", "result", "state", "amount", "binding", "root"])
def test_ambiguous_live_status_stays_pending(parent, shop, monkeypatch, part):
    from payments.infrastructure import robokassa

    sub = live(parent, shop)
    checkout_fields(sub.organization, parent)
    body = state_xml(parent, "100")
    changes = {
        "currency": (b"<OutCurrLabel>RUB</OutCurrLabel>", b""),
        "result": (b"<Code>0</Code>", b"<Code>0</Code><Code>0</Code>"),
        "state": (b"<Code>100</Code>", b"<Code>100</Code><Code>10</Code>"),
        "amount": (b"</OutSum>", b"</OutSum><OutSum>19.99</OutSum>"),
        "binding": (b"</UserFields>", b"<Field><Name>Shp_cf</Name><Value>bad</Value></Field></UserFields>"),
        "root": (b"OperationStateResponse", b"Unexpected"),
    }
    old, new = changes[part]
    body = body.replace(old, new)
    monkeypatch.setattr(robokassa, "post_form", lambda *args: body)
    PaymentService.recover_pending(parent.pk)
    parent.refresh_from_db()
    assert parent.status == PaymentStatus.PENDING


def test_missing_credentials_return_service_unavailable(parent, organization, shop):
    shop.PAYMENT_PROVIDER = "mock"
    shop.ROBOKASSA_PASSWORD_1 = ""
    response = project_client(organization).post(
        "/api/v1/payment-attempts/", {"invoice_id": parent.invoice_id}, format="json"
    )
    assert response.status_code == 503
    assert response.json()["code"] == "service_unavailable"
    parent.refresh_from_db()
    assert parent.status == PaymentStatus.PENDING


def test_late_first_success_does_not_hide_second_hosted_charge(parent, organization, shop, monkeypatch):
    from datetime import timedelta
    from django.utils import timezone
    from invoices.application.services import InvoiceService
    from payments.domain.models import PaymentAttempt
    from payments.infrastructure import robokassa
    from tests.test_robokassa_acceptance import confirmation, notify

    sub = live(parent, shop)
    first = checkout_fields(organization, parent)
    monkeypatch.setattr(robokassa, "post_form", lambda *args: state_xml(parent, "10"))
    PaymentService.recover_pending(parent.pk)
    invoice = parent.invoice
    type(invoice).objects.filter(pk=invoice.pk).update(next_retry_at=timezone.now() - timedelta(seconds=1))
    InvoiceService.retry_due(invoice.pk)
    retry = PaymentAttempt.objects.exclude(pk=parent.pk).get(invoice=invoice)
    checkout_fields(organization, retry)
    assert notify(confirmation(first, shop.ROBOKASSA_PASSWORD_2)).status_code == 200
    monkeypatch.setattr(robokassa, "post_form", lambda *args: state_xml(retry, "100"))
    PaymentService.recover_pending(retry.pk)
    retry.refresh_from_db()
    assert retry.needs_reconciliation
    assert retry.status == PaymentStatus.PENDING


def test_transport_errors_do_not_log_credentials(parent, shop, monkeypatch, caplog):
    from payments.infrastructure import robokassa

    sub = live(parent, shop)
    checkout_fields(sub.organization, parent)

    def transport(*args):
        raise OSError("private-token fixture-result-password")
    monkeypatch.setattr(robokassa, "post_form", transport)
    PaymentService.recover_pending(parent.pk)
    assert "private-token" not in caplog.text
    assert "fixture-result-password" not in caplog.text
    assert "could not be verified" in caplog.text


def test_unknown_operation_stays_pending_without_warning(parent, shop, monkeypatch, caplog):
    from payments.infrastructure import robokassa

    sub = live(parent, shop)
    checkout_fields(sub.organization, parent)
    body = b'<OperationStateResponse xmlns="http://merchant.roboxchange.com/WebService/"><Result><Code>3</Code></Result></OperationStateResponse>'
    monkeypatch.setattr(robokassa, "post_form", lambda *args: body)
    PaymentService.recover_pending(parent.pk)
    parent.refresh_from_db()
    assert parent.status == PaymentStatus.PENDING
    assert "could not be verified" not in caplog.text


def test_reissued_unpaid_recurring_invoice_cannot_reactivate(parent, organization, shop, monkeypatch):
    from datetime import timedelta
    from django.utils import timezone
    from invoices.application.services import InvoiceService
    from payments.domain.models import PaymentAttempt
    from payments.infrastructure import robokassa
    from tests.test_robokassa_acceptance import confirmation, notify

    sub = live(parent, shop)
    first = checkout_fields(organization, parent)
    assert notify(confirmation(first, shop.ROBOKASSA_PASSWORD_2)).status_code == 200
    due = timezone.now() - timedelta(seconds=1)
    Subscription.objects.filter(pk=sub.pk).update(current_period_start=due-timedelta(days=30), current_period_end=due)
    def transport(path, fields):
        if path == robokassa.STATE_PATH:
            return state_xml(PaymentAttempt.objects.get(pk=fields["InvoiceID"]), "10")
        return b"OK"
    monkeypatch.setattr(robokassa, "post_form", transport)
    SubscriptionService.renew(sub)
    invoice = sub.invoices.exclude(pk=parent.invoice_id).get()
    attempt = invoice.payment_attempts.get()
    PaymentService.recover_pending(attempt.pk)
    type(invoice).objects.filter(pk=invoice.pk).update(next_retry_at=timezone.now()-timedelta(seconds=1))
    InvoiceService.retry_due(invoice.pk)
    SubscriptionService.reactivate(sub)
    sub.refresh_from_db()
    assert sub.status == SubscriptionStatus.OVERDUE


def test_sweep_skips_unpublished_checkout(parent, shop, monkeypatch):
    from datetime import timedelta
    from django.utils import timezone
    from invoices.tasks import reconcile_stuck
    from payments.domain.models import PaymentAttempt

    PaymentAttempt.objects.filter(pk=parent.pk).update(attempted_at=timezone.now()-timedelta(hours=1))
    seen = []
    monkeypatch.setattr(PaymentService, "recover_pending", lambda pk: seen.append(pk))
    reconcile_stuck()
    assert parent.pk not in seen
    checkout_fields(parent.organization, parent)
    reconcile_stuck()
    assert parent.pk in seen
