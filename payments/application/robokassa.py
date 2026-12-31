import hmac

from django.db import transaction
from django.utils import timezone

from invoices.domain.models import PAYABLE_INVOICE_STATUSES, Invoice
from payments.application.gateway import ChargeRequest
from payments.domain.models import PaymentAttempt, PaymentStatus
from payments.infrastructure import robokassa
from subscriptions.domain.models import Subscription, SubscriptionStatus


def _locked_payment(payment_id):
    subscription_id, invoice_id = PaymentAttempt.objects.values_list(
        "invoice__subscription_id", "invoice_id",
    ).get(pk=payment_id)
    subscription = Subscription.objects.select_for_update().get(pk=subscription_id)
    invoice = Invoice.objects.select_for_update().get(pk=invoice_id)
    payment = PaymentAttempt.objects.select_for_update().get(pk=payment_id)
    return subscription, invoice, payment


def _request(payment, subscription, parent_id=None):
    return ChargeRequest(
        amount=payment.amount,
        currency=payment.currency,
        provider_customer_id="",
        provider_payment_method_id="",
        idempotency_key=payment.provider_idempotency_key,
        payment_id=payment.pk,
        parent_id=parent_id,
        merchant=subscription.payment_merchant,
        test_mode=subscription.payment_test_mode,
        organization_id=subscription.organization_id,
    )


def checkout_url(payment):
    with transaction.atomic():
        subscription, invoice, payment = _locked_payment(payment.pk)
        if (
            payment.provider != "robokassa"
            or payment.status != PaymentStatus.PENDING
            or payment.needs_reconciliation
            or invoice.status not in PAYABLE_INVOICE_STATUSES
            or subscription.status not in (SubscriptionStatus.PAYMENT_PENDING, SubscriptionStatus.OVERDUE)
            or PaymentAttempt.objects.filter(
                invoice__subscription=subscription, provider="robokassa", status=PaymentStatus.SUCCESS,
            ).exists()
        ):
            raise robokassa.RobokassaError("This payment cannot be opened for checkout.")
        url = robokassa.checkout_url(_request(payment, subscription))
        if payment.dispatch_started_at is None:
            payment.dispatch_started_at = timezone.now()
            payment.save(update_fields=["dispatch_started_at"])
        return url


def prepare(payment_id):
    with transaction.atomic():
        subscription, invoice, payment = _locked_payment(payment_id)
        robokassa.validate_config(subscription.payment_merchant, subscription.payment_test_mode, subscription.organization_id)
        if payment.provider != "robokassa" or payment.status != PaymentStatus.PENDING or payment.needs_reconciliation:
            return None, None
        if payment.dispatch_started_at:
            if not subscription.payment_test_mode:
                return "status", _request(payment, subscription)
            return None, None
        parent = PaymentAttempt.objects.filter(
            invoice__subscription=subscription,
            provider="robokassa",
            status=PaymentStatus.SUCCESS,
        ).order_by("pk").first()
        if parent is None:
            return None, None
        if subscription.status == SubscriptionStatus.CANCELED or invoice.status not in PAYABLE_INVOICE_STATUSES:
            return None, None
        request = _request(payment, subscription, parent.pk)
        robokassa.request_fields(request)
        payment.dispatch_started_at = timezone.now()
        payment.save(update_fields=["dispatch_started_at"])
        return "charge", request


def receive_result(data):
    from payments.application.services import PaymentService

    payment_id, amount, binding = robokassa.parse_result(data)
    with transaction.atomic():
        try:
            subscription, invoice, payment = _locked_payment(payment_id)
        except PaymentAttempt.DoesNotExist as exc:
            raise robokassa.RobokassaError("Unknown payment.") from exc
        robokassa.validate_config(subscription.payment_merchant, subscription.payment_test_mode, subscription.organization_id)
        if (
            payment.provider != "robokassa"
            or payment.amount != amount
            or payment.currency != "RUB"
            or not hmac.compare_digest(payment.provider_idempotency_key, binding)
        ):
            raise robokassa.RobokassaError("Payment result does not match the payment.")
        PaymentService.handle_webhook(
            "payment.succeeded",
            {"payment_attempt_id": payment.pk, "status": "success", "provider_charge_id": str(payment.pk)},
            provider="robokassa",
            provider_event_id=f"result:{payment.pk}",
        )
    return payment_id
