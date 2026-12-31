from contextlib import contextmanager
from datetime import timedelta, timezone as tz

from django.db import transaction
from django.db.models.functions import Now
from django.utils import timezone

from subscriptions.domain.models import Subscription, SubscriptionStatus
from subscriptions.models import EntitlementBoundary

GRANTING_STATUSES = (SubscriptionStatus.ACTIVE, SubscriptionStatus.TRIAL)
INACTIVE_REASONS = ("payment_pending", "overdue", "scheduled", "expired", "canceled", "no_subscription")


def _periods(customer_id, organization_id):
    return list(
        Subscription.objects.filter(customer_id=customer_id, organization_id=organization_id)
        .values_list("status", "current_period_start", "current_period_end")
    )


def _timestamp(value):
    return value.astimezone(tz.utc).isoformat().replace("+00:00", "Z")


def _answer(periods, at):
    grants = []
    reasons = {"no_subscription"}
    for status, start, end in periods:
        if status not in GRANTING_STATUSES:
            reasons.add(status)
        elif at < start:
            reasons.add("scheduled")
        elif at >= end:
            reasons.add("expired")
        else:
            grants.append((end, status == SubscriptionStatus.ACTIVE, status))

    if grants:
        end, _, status = max(grants)
        return {"active": True, "until": _timestamp(end), "reason": status}
    reason = next(reason for reason in INACTIVE_REASONS if reason in reasons)
    return {"active": False, "until": None, "reason": reason}


def customer_entitlement(customer):
    rows = list(
        Subscription.objects.filter(customer_id=customer.pk, organization_id=customer.organization_id)
        .annotate(as_of=Now()).values_list("status", "current_period_start", "current_period_end", "as_of")
    )
    if not rows:
        return {"active": False, "until": None, "reason": "no_subscription"}
    return _answer([row[:3] for row in rows], rows[0][3])


def _boundaries(periods):
    return sorted({
        boundary for status, start, end in periods if status in GRANTING_STATUSES
        for boundary in (start, end)
    })


def _record_change(customer_id, organization_id, at, before, after):
    from events.services import record_event

    if before == after:
        return

    record_event(organization_id, "entitlement.changed", {
        "customer_id": customer_id, "effective_at": _timestamp(at),
        "before": before, "after": after,
    })


def _record_elapsed(checkpoint, organization_id, periods, at):
    if checkpoint.next_at is None or checkpoint.next_at > at:
        return
    for boundary in _boundaries(periods):
        if checkpoint.next_at <= boundary <= at:
            _record_change(
                checkpoint.customer_id, organization_id, boundary,
                _answer(periods, boundary - timedelta(microseconds=1)), _answer(periods, boundary),
            )


def _schedule(checkpoint, periods, at):
    next_at = next((b for b in _boundaries(periods) if b > at), None)
    if next_at != checkpoint.next_at:
        checkpoint.next_at = next_at
        checkpoint.save(update_fields=["next_at"])


@contextmanager
def entitlement_change(customer_id, organization_id):
    """Compare the customer's answer across one atomic subscription mutation."""
    checkpoint, _ = EntitlementBoundary.objects.select_for_update().get_or_create(customer_id=customer_id)
    at = timezone.now()
    periods = _periods(customer_id, organization_id)
    _record_elapsed(checkpoint, organization_id, periods, at)
    before = _answer(periods, at)
    yield at
    periods = _periods(customer_id, organization_id)
    _record_change(customer_id, organization_id, at, before, _answer(periods, at))
    _schedule(checkpoint, periods, at)


@transaction.atomic
def process_entitlement_boundary(customer_id):
    checkpoint = (
        EntitlementBoundary.objects.select_for_update(of=("self",)).select_related("customer")
        .filter(customer_id=customer_id).first()
    )
    at = timezone.now()
    if checkpoint is None or checkpoint.next_at is None or checkpoint.next_at > at:
        return
    organization_id = checkpoint.customer.organization_id
    periods = _periods(customer_id, organization_id)
    _record_elapsed(checkpoint, organization_id, periods, at)
    _schedule(checkpoint, periods, at)
