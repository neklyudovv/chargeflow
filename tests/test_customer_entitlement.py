from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone as tz
from threading import Barrier

import pytest
from django.db import close_old_connections, transaction
from django.db.models import Value
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import ApiKey, Customer, Organization
from plans.models import Plan
from subscriptions.application.services import SubscriptionService
from subscriptions.domain.models import Subscription

DAY = timedelta(days=1)
START = datetime(2026, 11, 1, 12, tzinfo=tz.utc)


def snapshot(reason, until=None):
    return {
        "active": until is not None, "reason": reason,
        "until": until.isoformat().replace("+00:00", "Z") if until else None,
    }


@pytest.fixture
def clock(monkeypatch):
    def set_time(at):
        monkeypatch.setattr(timezone, "now", lambda: at)
        monkeypatch.setattr("subscriptions.application.entitlements.Now", lambda: Value(at))

    set_time(START)
    return set_time


@pytest.fixture
def client(organization):
    _, key = ApiKey.create_for_organization(organization, scope="read")
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {key}")
    return client


def read(client, customer):
    response = client.get(f"/api/v1/customers/{customer.pk}/entitlement/")
    assert response.status_code == 200
    return response.json()


def changes(customer):
    from events.models import OutboxMessage

    rows = OutboxMessage.objects.filter(event_type="entitlement.changed").order_by("pk")
    result = []
    for row in rows:
        assert row.organization_id == customer.organization_id
        assert row.payload["customer_id"] == customer.pk
        result.append((row.payload["before"], row.payload["after"]))
    return result


def make_plan(customer, name, **kwargs):
    return Plan.objects.create(organization=customer.organization, name=name, price="12", **kwargs)


def test_customer_lookup_is_project_scoped_and_read_only(client, customer):
    url = f"/api/v1/customers/{customer.pk}/entitlement/"
    assert APIClient().get(url).status_code == 401
    assert read(client, customer) == snapshot("no_subscription")
    assert client.post(url, {}, format="json").status_code in (403, 405)
    other = Organization.objects.create(owner=customer.organization.owner, name="Other")
    foreign = Customer.objects.create(organization=other, email=customer.email)
    assert client.get(f"/api/v1/customers/{foreign.pk}/entitlement/").status_code == 404


def test_read_observes_period_boundaries_without_billing_jobs(client, customer, plan, clock):
    end = START + DAY
    Subscription.objects.create(customer=customer, plan=plan, status="trial",
                                current_period_start=START, current_period_end=end)
    clock(START - timedelta(microseconds=1))
    assert read(client, customer) == snapshot("scheduled")
    clock(START)
    assert read(client, customer) == snapshot("trial", end)
    clock(end)
    assert read(client, customer) == snapshot("expired")


def test_sibling_changes_only_emit_when_the_customer_answer_changes(client, customer, clock):
    short = make_plan(customer, "Day", interval="day")
    trial_plan = make_plan(customer, "Trial", trial_period_days=7)
    week = make_plan(customer, "Week", interval="week")
    trial = SubscriptionService.create(customer, trial_plan, "trial-key")
    SubscriptionService.create(customer, trial_plan, "trial-key")
    day = SubscriptionService.create(customer, short)
    paid = SubscriptionService.create(customer, week)
    SubscriptionService.mark_overdue(day)
    SubscriptionService.cancel(paid)
    SubscriptionService.cancel(trial)
    assert read(client, customer) == snapshot("overdue")
    SubscriptionService.reactivate(day)
    SubscriptionService.reactivate(day)
    SubscriptionService.cancel(day)
    assert read(client, customer) == snapshot("canceled")
    trial_access = snapshot("trial", START + 7 * DAY)
    paid_access = snapshot("active", START + 7 * DAY)
    day_access = snapshot("active", START + DAY)
    assert changes(customer) == [
        (snapshot("no_subscription"), trial_access),
        (trial_access, paid_access),
        (paid_access, trial_access),
        (trial_access, snapshot("overdue")),
        (snapshot("overdue"), day_access),
        (day_access, snapshot("canceled")),
    ]


def test_expiry_activation_and_renewal_report_distinct_aggregate_answers(customer, clock):
    from subscriptions.tasks import run_entitlement_boundaries

    trial_plan = make_plan(customer, "Trial", interval="day", trial_period_days=2)
    sub = SubscriptionService.create(customer, trial_plan)
    end = START + 2 * DAY
    clock(end + timedelta(minutes=5))
    SubscriptionService.activate(sub)
    clock(end + DAY)
    run_entitlement_boundaries()
    run_entitlement_boundaries()
    SubscriptionService.renew(sub)
    trial = snapshot("trial", end)
    paid = snapshot("active", end + DAY)
    expired = snapshot("expired")
    assert changes(customer) == [
        (snapshot("no_subscription"), trial), (trial, expired),
        (expired, paid), (paid, expired), (expired, snapshot("active", end + 2 * DAY)),
    ]


def test_rollback_restores_entitlement_and_pending_boundary(customer, clock):
    from subscriptions.tasks import run_entitlement_boundaries

    sub = SubscriptionService.create(customer, make_plan(customer, "Trial", trial_period_days=1))
    clock(START + DAY)
    with pytest.raises(RuntimeError, match="abort"), transaction.atomic():
        SubscriptionService.cancel(sub)
        assert changes(customer)[-1] == (snapshot("expired"), snapshot("canceled"))
        raise RuntimeError("abort")
    run_entitlement_boundaries()
    trial = snapshot("trial", START + DAY)
    assert changes(customer) == [
        (snapshot("no_subscription"), trial), (trial, snapshot("expired")),
    ]


@pytest.mark.django_db(transaction=True)
def test_concurrent_sibling_cancellations_emit_one_revocation(customer, clock):
    subscriptions = [
        SubscriptionService.create(customer, make_plan(customer, name, trial_period_days=1))
        for name in ("First", "Second")
    ]
    ready = Barrier(2)

    def cancel(sub):
        try:
            ready.wait(timeout=5)
            SubscriptionService.cancel(sub)
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(cancel, subscriptions))
    access = snapshot("trial", START + DAY)
    assert changes(customer) == [
        (snapshot("no_subscription"), access), (access, snapshot("canceled")),
    ]
