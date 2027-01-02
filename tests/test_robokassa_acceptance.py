import hashlib
import hmac
import json
import time
from datetime import timedelta
from urllib.parse import parse_qsl, urlencode, urlsplit

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import ApiKey, Organization
from events.models import OutboxMessage
from invoices.domain.models import InvoiceStatus
from payments.application.services import PaymentService
from payments.domain.models import PaymentAttempt, PaymentStatus
from subscriptions.application.entitlements import customer_entitlement
from subscriptions.application.services import SubscriptionService
from subscriptions.domain.models import Subscription

pytestmark = pytest.mark.django_db(transaction=True)

RESULT = "/api/v1/webhooks/robokassa/result/"


@pytest.fixture
def shop(settings):
    settings.PAYMENT_PROVIDER = "robokassa"
    settings.ROBOKASSA_MERCHANT_LOGIN = "fixture-shop"
    settings.ROBOKASSA_PASSWORD_1 = "fixture-request-password"
    settings.ROBOKASSA_PASSWORD_2 = "fixture-result-password"
    settings.ROBOKASSA_TEST_MODE = True
    return settings


def project_client(project, scope=ApiKey.Scope.READ_WRITE):
    _, key = ApiKey.create_for_organization(project, scope=scope)
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {key}")
    return client


@pytest.fixture
def parent(shop, plan, customer):
    plan.currency = "RUB"
    plan.save()
    sub = SubscriptionService.create(customer, plan)
    return sub.invoices.get().payment_attempts.get()


def checkout(client, attempt):
    return client.post(f"/api/v1/payment-attempts/{attempt.pk}/checkout/", {}, format="json")


def checkout_fields(organization, attempt):
    response = checkout(project_client(organization), attempt)
    assert response.status_code == 200
    parts = urlsplit(response.json()["url"])
    assert (parts.scheme, parts.netloc, parts.path) == (
        "https", "auth.robokassa.ru", "/Merchant/Index.aspx",
    )
    return dict(parse_qsl(parts.query, strict_parsing=True))


def signature(fields, password, merchant=None):
    parts = [fields["OutSum"], fields["InvId"], password]
    if merchant is not None:
        parts.insert(0, merchant)
    parts.extend(f"{key}={fields[key]}" for key in sorted(fields) if key.startswith("Shp_"))
    return hashlib.sha256(":".join(parts).encode()).hexdigest()


def confirmation(fields, password, amount="19.990000"):
    data = {key: value for key, value in fields.items() if key.startswith("Shp_")}
    data.update(OutSum=amount, InvId=fields["InvId"])
    data["SignatureValue"] = signature(data, password).upper()
    return data


def notify(fields):
    return APIClient().post(RESULT, urlencode(fields), content_type="application/x-www-form-urlencoded")


def test_first_payment_waits_for_a_signed_checkout_confirmation(parent, customer, organization, shop):
    assert parent.provider == "robokassa"
    assert parent.status == PaymentStatus.PENDING
    assert parent.invoice.status == InvoiceStatus.ISSUED
    assert not customer_entitlement(customer)["active"]
    fields = checkout_fields(organization, parent)
    assert fields["OutSum"] == "19.99"
    assert fields["InvId"] == str(parent.pk)
    assert fields["MerchantLogin"] == shop.ROBOKASSA_MERCHANT_LOGIN
    assert fields["Recurring"].lower() == "true"
    assert fields["IsTest"] == "1"
    assert fields["SignatureValue"].lower() == signature(fields, shop.ROBOKASSA_PASSWORD_1, fields["MerchantLogin"])
    assert any(key.startswith("Shp_") for key in fields)
    assert "PreviousInvoiceID" not in fields
    assert checkout_fields(organization, parent) == fields
    result = confirmation(fields, shop.ROBOKASSA_PASSWORD_2)
    for _ in range(2):
        response = notify(result)
        assert response.status_code == 200
        assert response.content == f"OK{parent.pk}".encode()
        assert response["Content-Type"].split(";")[0] == "text/plain"
    parent.refresh_from_db()
    assert parent.status == PaymentStatus.SUCCESS
    assert parent.invoice.status == InvoiceStatus.PAID
    assert customer_entitlement(customer)["active"]
    assert OutboxMessage.objects.filter(event_type="payment.succeeded").count() == 1


@pytest.mark.parametrize("invalid", ["signature", "signed_amount", "missing_binding", "duplicate_amount"])
def test_invalid_result_never_settles(parent, organization, shop, invalid):
    fields = checkout_fields(organization, parent)
    data = confirmation(fields, shop.ROBOKASSA_PASSWORD_2, "0.01" if invalid == "signed_amount" else "19.99")
    if invalid == "signature":
        data["SignatureValue"] = signature(data, shop.ROBOKASSA_PASSWORD_1)
    if invalid == "missing_binding":
        data = {key: value for key, value in data.items() if not key.startswith("Shp_")}
        data["SignatureValue"] = signature(data, shop.ROBOKASSA_PASSWORD_2)
    pairs = list(data.items())
    if invalid == "duplicate_amount":
        pairs.insert(0, ("OutSum", "0.01"))
    assert 400 <= notify(pairs).status_code < 500
    parent.refresh_from_db()
    assert parent.status == PaymentStatus.PENDING
    assert parent.invoice.status == InvoiceStatus.ISSUED


def test_checkout_requires_write_access_to_the_payment_project(parent, organization):
    other = Organization.objects.create(owner=organization.owner, name="Another project")
    assert checkout(project_client(other), parent).status_code == 404
    assert checkout(project_client(organization, ApiKey.Scope.READ), parent).status_code == 403
    assert checkout(APIClient(), parent).status_code == 401


def test_mock_notification_cannot_confirm_robokassa_payment(parent, shop):
    event = {"provider": "mock", "provider_event_id": "fixture-mock-result", "event_type": "updated",
             "payload": {"payment_attempt_id": parent.pk, "status": "success", "provider_charge_id": "fixture-charge"}}
    body = json.dumps(event).encode()
    timestamp = str(int(time.time()))
    digest = hmac.new(shop.WEBHOOK_SECRET.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()
    APIClient().post("/api/v1/webhooks/payments/", body, content_type="application/json",
                     HTTP_X_WEBHOOK_SIGNATURE=f"t={timestamp},v1={digest}")
    parent.refresh_from_db()
    assert parent.status == PaymentStatus.PENDING
    assert parent.invoice.status == InvoiceStatus.ISSUED


def test_recurring_uses_confirmed_parent_and_only_submits_once(parent, organization, shop, monkeypatch):
    from payments.infrastructure import robokassa

    submitted = []

    def request(path, fields):
        assert path == "/Merchant/Recurring"
        submitted.append(dict(fields))
        return f"OK{fields['InvId']}".encode()

    monkeypatch.setattr(robokassa, "post_form", request)
    first = checkout_fields(organization, parent)
    assert notify(confirmation(first, shop.ROBOKASSA_PASSWORD_2)).status_code == 200
    due = timezone.now() - timedelta(seconds=1)
    sub = parent.invoice.subscription
    Subscription.objects.filter(pk=sub.pk).update(current_period_start=due - timedelta(days=30), current_period_end=due)
    SubscriptionService.renew(sub)
    child = PaymentAttempt.objects.exclude(pk=parent.pk).get(invoice__subscription=sub)
    assert child.status == PaymentStatus.PENDING
    PaymentService.recover_pending(child.pk)
    assert len(submitted) == 1
    fields = {key: str(value) for key, value in submitted[0].items()}
    assert fields["PreviousInvoiceID"] == str(parent.pk)
    assert fields["InvId"] == str(child.pk)
    assert "Recurring" not in fields
    assert fields["IsTest"] == "1"
    assert fields["SignatureValue"].lower() == signature(fields, shop.ROBOKASSA_PASSWORD_1, fields["MerchantLogin"])
    assert child.invoice.status == InvoiceStatus.ISSUED
    assert notify(confirmation(fields, shop.ROBOKASSA_PASSWORD_2)).content == f"OK{child.pk}".encode()
    child.refresh_from_db()
    assert child.status == PaymentStatus.SUCCESS
    assert child.invoice.status == InvoiceStatus.PAID
