import pytest
from accounts.models import OrganizationMembership
from subscriptions.application.services import SubscriptionError, SubscriptionService
from tests.test_project_security import client_for


@pytest.mark.django_db(transaction=True)
def test_unconfigured_production_project_cannot_create_subscription(settings, customer, plan):
    settings.DEBUG = False
    settings.PAYMENT_ALLOW_LEGACY_SANDBOX = False
    with pytest.raises(SubscriptionError):
        SubscriptionService.create(customer, plan)
    assert not customer.subscriptions.exists()


@pytest.mark.django_db(transaction=True)
def test_mock_requires_explicit_mode_and_no_encryption_key(settings, user, organization):
    settings.PAYMENT_CONNECTION_KEY = ""
    OrganizationMembership.objects.create(user=user, organization=organization, role="owner")
    client = client_for(user)
    path = "/api/v1/payment-connection/"
    assert client.put(path, {"provider": "mock"}, format="json").status_code == 400
    assert client.put(path, "provider=mock", content_type="application/x-www-form-urlencoded").status_code == 400
    assert client.put(path, "provider=mock&test_mode=true&test_mode=false", content_type="application/x-www-form-urlencoded").status_code == 400
    assert client.put(path, "provider=robokassa&test_mode=true&merchant_login=shop&password_1=first&password_1=second&password_2=third", content_type="application/x-www-form-urlencoded").status_code == 400
    response = client.put(path, {"provider": "mock", "test_mode": True}, format="json")
    assert response.status_code == 200
    assert client.put(path, {"provider": "mock", "test_mode": True}, format="json").json()["id"] == response.json()["id"]


@pytest.mark.django_db(transaction=True)
def test_connection_rejects_bad_inputs_and_cross_mode_reuse(settings, user, organization):
    from cryptography.fernet import Fernet
    settings.PAYMENT_CONNECTION_KEY = Fernet.generate_key().decode()
    OrganizationMembership.objects.create(user=user, organization=organization, role="owner")
    client = client_for(user)
    path = "/api/v1/payment-connection/"
    shop = {"provider": "robokassa", "merchant_login": "shop", "test_mode": True,
            "password_1": "test-one", "password_2": "test-two"}
    original = client.put(path, shop, format="json").json()["id"]
    for changes in ({"password_1": 123}, {"password_1": "  "}, {"merchant_login": " "},
                    {"test_mode": False, "password_1": "test-two", "password_2": "live"}):
        assert client.put(path, {**shop, **changes}, format="json").status_code == 400
        assert client.get(path).json()["id"] == original
    assert client.put(path, '{"provider":"mock","test_mode":true,"test_mode":false}', content_type="application/json").status_code == 400


@pytest.mark.django_db(transaction=True)
def test_mock_callback_and_unavailable_key_manual_retry(settings, user, organization, plan):
    from cryptography.fernet import Fernet
    from tests.test_project_payment_connections import select, shop, start, fields
    from tests.test_robokassa_acceptance import confirmation, notify, project_client

    key = Fernet.generate_key().decode()
    settings.PAYMENT_CONNECTION_KEY = key
    OrganizationMembership.objects.create(user=user, organization=organization, role="owner")
    owner = client_for(user)
    plan.currency = "RUB"
    plan.save()
    select(owner, organization, shop("live"))
    _, attempt = start(organization, plan, "live@example.com")
    client = project_client(organization)
    payload = confirmation(fields(client, attempt), "result-live")
    settings.PAYMENT_CONNECTION_KEY = ""
    response = client.post("/api/v1/payment-attempts/", {"invoice_id": attempt.invoice_id}, format="json")
    assert response.status_code == 503
    attempt.refresh_from_db()
    assert attempt.status == "pending"
    settings.PAYMENT_CONNECTION_KEY = key
    select(owner, organization, {"provider": "mock", "test_mode": True})
    _, mock_attempt = start(organization, plan, "mock@example.com")
    payload["InvId"] = str(mock_attempt.pk)
    assert notify(payload).status_code == 400


@pytest.mark.django_db(transaction=True)
def test_live_revision_cannot_reuse_available_unscoped_legacy_test_password(settings, user, organization):
    from cryptography.fernet import Fernet

    settings.PAYMENT_CONNECTION_KEY = Fernet.generate_key().decode()
    settings.DEBUG = False
    settings.PAYMENT_ALLOW_LEGACY_SANDBOX = True
    settings.ROBOKASSA_PROJECT_ID = None
    settings.ROBOKASSA_TEST_MODE = True
    settings.ROBOKASSA_MERCHANT_LOGIN = "legacy-shop"
    settings.ROBOKASSA_PASSWORD_1 = "legacy-one"
    settings.ROBOKASSA_PASSWORD_2 = "legacy-two"
    OrganizationMembership.objects.create(user=user, organization=organization, role="owner")
    client = client_for(user)
    data = {"provider": "robokassa", "merchant_login": "legacy-shop", "test_mode": False,
            "password_1": "live-one", "password_2": "legacy-one"}
    assert client.put("/api/v1/payment-connection/", data, format="json").status_code == 400
    assert client.get("/api/v1/payment-connection/").status_code == 404
