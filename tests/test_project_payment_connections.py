import base64
import os
from urllib.parse import parse_qsl, urlencode, urlsplit

import pytest
from rest_framework.test import APIClient

from accounts.models import ApiKey, Customer, Organization, OrganizationMembership, User
from events.models import OutboxMessage
from plans.models import Plan
from subscriptions.domain.models import Subscription
from tests.test_project_security import client_for
from tests.test_robokassa_acceptance import checkout, confirmation, notify, project_client, signature

pytestmark = pytest.mark.django_db(transaction=True)

CATALOG = "/api/v1/payment-connectors/"
CURRENT = "/api/v1/payment-connection/"


@pytest.fixture
def owner(user, organization, settings):
    settings.PAYMENT_CONNECTION_KEY = base64.urlsafe_b64encode(os.urandom(32)).decode()
    OrganizationMembership.objects.create(user=user, organization=organization, role="owner")
    return client_for(user)


def shop(name, test_mode=False):
    return {
        "provider": "robokassa", "merchant_login": name, "test_mode": test_mode,
        "password_1": f"request-{name}", "password_2": f"result-{name}",
    }


def select(owner, org, config):
    response = owner.put(CURRENT, config, format="json", HTTP_X_ORGANIZATION_ID=str(org.pk))
    assert response.status_code == 200
    public = response.json()
    assert public["provider"] == config["provider"]
    assert public["test_mode"] == config["test_mode"]
    assert "password_1" not in public and "password_2" not in public
    return public["id"]


def start(project, plan, email):
    customer = Customer.objects.create(organization=project, email=email)
    client = project_client(project)
    response = client.post("/api/v1/subscriptions/", {"customer_id": customer.pk, "plan_id": plan.pk}, format="json")
    assert response.status_code == 201
    attempt = Subscription.objects.get(pk=response.json()["id"]).invoices.get().payment_attempts.get()
    return customer, attempt


def fields(client, attempt):
    response = checkout(client, attempt)
    assert response.status_code == 200
    assert response["Cache-Control"] == "no-store"
    return dict(parse_qsl(urlsplit(response.json()["url"]).query))


def access(client, customer):
    response = client.get(f"/api/v1/customers/{customer.pk}/entitlement/")
    assert response.status_code == 200
    return response.json()["active"]


def test_catalog_and_owner_form(owner, organization):
    response = owner.get(CATALOG)
    assert response.status_code == 200
    catalog = {row["provider"]: row["fields"] for row in response.json()}
    assert set(catalog) == {"robokassa", "mock"}
    assert {"merchant_login", "password_1", "password_2", "test_mode"} <= {
        field["name"] for field in catalog["robokassa"]
    }
    config = shop("form-shop")
    response = owner.put(CURRENT, urlencode(config), content_type="application/x-www-form-urlencoded")
    assert response.status_code == 200
    saved = owner.get(CURRENT)
    assert saved.status_code == 200
    assert saved.json()["id"] == response.json()["id"]
    for secret in (config["password_1"], config["password_2"]):
        assert secret.encode() not in response.content + saved.content
    assert owner.put(CURRENT, {"provider": "mock", "test_mode": False}, format="json").status_code == 400
    assert owner.put(CURRENT, {"provider": "uninstalled", "test_mode": True}, format="json").status_code == 400
    assert owner.get(CURRENT).json()["id"] == saved.json()["id"]


@pytest.mark.parametrize("role", ["member", "admin", "read", "read_write", "anonymous"])
def test_owner_only_current_connection(owner, organization, role):
    config_id = select(owner, organization, shop("restricted-shop"))
    if role in ("member", "admin"):
        person = User.objects.create_user(username=role, email=f"{role}@example.com")
        OrganizationMembership.objects.create(organization=organization, user=person, role=role)
        client = client_for(person)
    elif role == "anonymous":
        client = APIClient()
    else:
        client = project_client(organization, role)
    expected = 401 if role == "anonymous" else 403
    assert client.get(CURRENT).status_code == expected
    assert client.put(CURRENT, {"provider": "mock", "test_mode": True}, format="json").status_code == expected
    assert owner.get(CURRENT).json()["id"] == config_id


def test_switch_and_password_rotation_pin_checkout_and_confirmation(owner, organization, plan):
    plan.currency = "RUB"
    plan.save()
    old = shop("first-shop")
    first_id = select(owner, organization, old)
    customer, original = start(organization, plan, "first@example.com")
    client = project_client(organization)
    initial = fields(client, original)
    assert initial["OutSum"] == "19.99"
    assert initial["MerchantLogin"] == old["merchant_login"] and "IsTest" not in initial
    assert initial["SignatureValue"].lower() == signature(initial, old["password_1"], initial["MerchantLogin"])
    assert not access(client, customer)

    rotated = {**shop("next-credentials"), "merchant_login": old["merchant_login"]}
    assert select(owner, organization, rotated) != first_id
    later_customer, later = start(organization, plan, "rotated@example.com")
    later_fields = fields(client, later)
    assert later_fields["SignatureValue"].lower() == signature(later_fields, rotated["password_1"], old["merchant_login"])
    select(owner, organization, {"provider": "mock", "test_mode": True})
    _, sandbox = start(organization, plan, "sandbox@example.com")
    assert sandbox.provider == "mock"
    assert fields(client, original) == initial
    assert notify(confirmation(initial, rotated["password_2"])).status_code == 400
    assert notify(confirmation(later_fields, old["password_2"])).status_code == 400
    assert not access(client, customer) and not access(client, later_customer)
    for _ in range(2):
        assert notify(confirmation(initial, old["password_2"])).status_code == 200
    assert access(client, customer)
    assert not access(client, later_customer)
    assert notify(confirmation(later_fields, rotated["password_2"])).status_code == 200
    assert access(client, later_customer)


def test_same_owner_selects_independent_projects(owner, user, organization, plan):
    other = Organization.objects.create(owner=user, name="Second")
    OrganizationMembership.objects.create(organization=other, user=user, role="owner")
    assert owner.get(CURRENT).status_code == 400
    first_shop = shop("project-a")
    other_shop = shop("project-b", test_mode=True)
    first_id = select(owner, organization, first_shop)
    second_id = select(owner, other, other_shop)
    assert first_id != second_id
    assert owner.get(CURRENT, HTTP_X_ORGANIZATION_ID=str(organization.pk)).json()["id"] == first_id
    assert owner.get(CURRENT, HTTP_X_ORGANIZATION_ID=str(other.pk)).json()["id"] == second_id
    plan.currency = "RUB"
    plan.save()
    second_plan = Plan.objects.create(organization=other, name="Second", currency="RUB", price="19.99")
    first_customer, first = start(organization, plan, "one@example.com")
    second_customer, second = start(other, second_plan, "two@example.com")
    first_client, second_client = project_client(organization), project_client(other)
    assert checkout(second_client, first).status_code == 404
    assert checkout(project_client(organization, ApiKey.Scope.READ), first).status_code == 403
    assert second_client.get(f"/api/v1/customers/{first_customer.pk}/entitlement/").status_code == 404
    first_fields, second_fields = fields(first_client, first), fields(second_client, second)
    assert "IsTest" not in first_fields and second_fields["IsTest"] == "1"
    assert notify(confirmation(first_fields, other_shop["password_2"])).status_code == 400
    assert not access(first_client, first_customer)
    assert notify(confirmation(second_fields, other_shop["password_2"])).status_code == 200
    assert access(second_client, second_customer) and not access(first_client, first_customer)


def test_client_cannot_replace_billing_inputs(owner, organization, plan, customer):
    config = shop("server-price")
    select(owner, organization, config)
    plan.currency = "RUB"
    plan.save()
    client = project_client(organization)
    create = {"customer_id": customer.pk, "plan_id": plan.pk}
    for extra in ({"provider": "mock"}, {"amount": "0.01"}, {"test_mode": True}):
        assert client.post("/api/v1/subscriptions/", {**create, **extra}, format="json").status_code == 400
    assert not Subscription.objects.filter(customer=customer).exists()
    person, attempt = start(organization, plan, "buyer@example.com")
    pay = fields(client, attempt)
    assert client.post(f"/api/v1/payment-attempts/{attempt.pk}/checkout/", {"amount": "0.01"}, format="json").status_code == 400
    assert notify(confirmation(pay, config["password_2"], amount="0.01")).status_code == 400
    assert not access(client, person)
    assert not OutboxMessage.objects.filter(event_type="payment.succeeded").exists()


def test_encrypted_connector_requires_available_key(owner, organization, settings):
    select(owner, organization, shop("key-check"))
    settings.PAYMENT_CONNECTION_KEY = ""
    response = owner.put(CURRENT, shop("replacement"), format="json")
    assert response.status_code == 503
    assert owner.get(CURRENT).json()["merchant_login"] == "key-check"
