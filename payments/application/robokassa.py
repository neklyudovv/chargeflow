import hmac
from dataclasses import dataclass, field

from django.db import transaction
from django.utils import timezone

from invoices.domain.models import PAYABLE_INVOICE_STATUSES, Invoice
from payments.application.gateway import ChargeRequest
from payments.domain.models import PaymentAttempt, PaymentStatus
from payments.infrastructure import robokassa
from subscriptions.domain.models import Subscription, SubscriptionStatus


@dataclass(frozen=True)
class RobokassaChargeRequest(ChargeRequest):
    password_1: str = field(default="", repr=False)
    password_2: str = field(default="", repr=False)


def _locked_payment(payment_id):
    subscription_id, invoice_id = PaymentAttempt.objects.values_list(
        "invoice__subscription_id", "invoice_id",
    ).get(pk=payment_id)
    subscription = Subscription.objects.select_for_update().get(pk=subscription_id)
    invoice = Invoice.objects.select_for_update().get(pk=invoice_id)
    payment = PaymentAttempt.objects.select_for_update().get(pk=payment_id)
    return subscription, invoice, payment


def _credentials(subscription):
    if subscription.payment_connection_id:
        connection = subscription.payment_connection
        if (connection.organization_id != subscription.organization_id or connection.provider != subscription.payment_provider
                or connection.merchant_login != subscription.payment_merchant or connection.test_mode != subscription.payment_test_mode):
            raise robokassa.RobokassaError("Payment connection does not match the payment.")
        try:
            credentials = connection.credentials()
            if any(not isinstance(credentials.get(name), str) or not credentials[name] for name in ("password_1", "password_2")):
                raise ValueError
            return credentials
        except ValueError:
            raise robokassa.RobokassaError("Payment connection is unavailable.") from None
    robokassa.validate_config(subscription.payment_merchant, subscription.payment_test_mode, subscription.organization_id)
    from django.conf import settings
    return {"password_1": settings.ROBOKASSA_PASSWORD_1, "password_2": settings.ROBOKASSA_PASSWORD_2}


def _request(payment, subscription, parent_id=None):
    credentials = _credentials(subscription)
    return RobokassaChargeRequest(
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
        password_1=credentials["password_1"],
        password_2=credentials["password_2"],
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
        _credentials(subscription)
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
        if payment.provider != "robokassa" or subscription.payment_provider != "robokassa":
            raise robokassa.RobokassaError("Invalid payment result.")
        credentials = _credentials(subscription)
        if "IsTest" in data and (len(data.getlist("IsTest")) != 1 or data["IsTest"] != ("1" if subscription.payment_test_mode else "0")):
            raise robokassa.RobokassaError("Invalid payment result.")
        robokassa.verify_result(data, credentials["password_2"])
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
