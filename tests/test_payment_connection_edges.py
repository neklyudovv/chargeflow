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
