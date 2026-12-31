from decimal import Decimal

from events import services


def monthly_revenue(plan):
    price = plan.price
    if plan.interval == "year":
        amount = price / 12
    else:
        factor = {"day": Decimal("30.4375"), "week": Decimal("4.348"), "month": 1}
        amount = price * factor[plan.interval]
    return amount.quantize(Decimal("0.0001"))


def subscription_event(subscription, event_type, movement_type="none", **details):
    mrr = subscription.recognized_mrr or Decimal("0")
    delta = {"new": mrr, "churn": -mrr}.get(movement_type, Decimal("0"))
    if event_type == "subscription.overdue":
        at_risk = subscription.recognized_mrr
        if at_risk is None:
            at_risk = subscription.pending_mrr if subscription.pending_mrr is not None else monthly_revenue(subscription.plan)
        details["at_risk_mrr"] = format(at_risk, "f")
    services.record_event(subscription.organization_id, event_type, {
        "subscription_id": subscription.pk,
        "customer_id": subscription.customer_id,
        "plan_id": subscription.plan_id,
        "status": subscription.status,
        "currency": subscription.mrr_currency or subscription.plan.currency,
        "started_at": subscription.created_at.isoformat(),
        "current_period_start": subscription.current_period_start.isoformat(),
        "current_period_end": subscription.current_period_end.isoformat(),
        "mrr_delta": format(delta, "f"),
        "movement_type": movement_type,
        **details,
    })


def invoice_event(invoice, event_type, **details):
    services.record_event(invoice.organization_id, event_type, {
        "invoice_id": invoice.pk,
        "subscription_id": invoice.subscription_id,
        "plan_id": invoice.subscription.plan_id,
        "customer_id": invoice.subscription.customer_id,
        "status": invoice.status,
        "total": str(invoice.total),
        "currency": invoice.currency,
        "period_start": invoice.period_start.isoformat(),
        "period_end": invoice.period_end.isoformat(),
        **details,
    })


def payment_event(payment, subscription, event_type, **details):
    services.record_event(payment.organization_id, event_type, {
        "payment_attempt_id": payment.pk,
        "invoice_id": payment.invoice_id,
        "subscription_id": subscription.pk,
        "plan_id": subscription.plan_id,
        "customer_id": subscription.customer_id,
        "status": payment.status,
        "amount": str(payment.amount),
        "currency": payment.currency,
        "provider": payment.provider,
        **details,
    })
