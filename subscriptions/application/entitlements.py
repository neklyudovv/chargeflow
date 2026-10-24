from datetime import timezone as tz

from django.utils import timezone

from subscriptions.domain.models import Subscription, SubscriptionStatus


GRANTING_STATUSES = (SubscriptionStatus.ACTIVE, SubscriptionStatus.TRIAL)
INACTIVE_REASONS = ("overdue", "scheduled", "expired", "canceled", "no_subscription")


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
    periods = _periods(customer.pk, customer.organization_id)
    return _answer(periods, timezone.now())

