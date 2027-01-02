import calendar
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from accounts.models import Customer, Organization
from events.billing import monthly_revenue, subscription_event
from invoices.application.services import InvoiceService
from invoices.domain.models import InvoiceStatus
from plans.models import Plan, PlanStatus
from payments.connections import CONNECTORS
from subscriptions.application.entitlements import entitlement_change
from subscriptions.domain.models import (
    CancellationReason,
    InvalidStatusTransition,
    Subscription,
    SubscriptionStatus,
)


class SubscriptionConflict(Exception):
    def __init__(self, message, code="idempotency_conflict"):
        self.code = code
        super().__init__(message)


class SubscriptionError(ValueError):
    def __init__(self, message, code="invalid_request"):
        self.code = code
        super().__init__(message)


class SubscriptionService:
    @staticmethod
    def _add_months(dt, months, anchor_day=None):
        total = dt.month - 1 + months
        year = dt.year + total // 12
        month = total % 12 + 1
        day = min(anchor_day or dt.day, calendar.monthrange(year, month)[1])
        return dt.replace(year=year, month=month, day=day)

    @staticmethod
    def _compute_period_end(start, plan: Plan, anchor_day=None, interval=None):
        interval = interval or plan.interval
        if interval == "day":
            return start + timedelta(days=1)
        if interval == "week":
            return start + timedelta(weeks=1)
        if interval == "month":
            return SubscriptionService._add_months(start, 1, anchor_day)
        if interval == "year":
            return SubscriptionService._add_months(start, 12, anchor_day)
        raise ValueError(f"Unknown billing interval '{interval}'")

    @staticmethod
    @transaction.atomic
    def create(customer: Customer, plan: Plan, idempotency_key: str | None = None) -> Subscription:
        if idempotency_key is not None and (not idempotency_key.strip() or len(idempotency_key) > 255):
            raise ValueError("Idempotency key must contain 1 to 255 characters.")
        organization_id = customer.organization_id
        Organization.objects.select_for_update(no_key=True).get(pk=organization_id)
        customer, plan = Subscription.lock_parents(customer.pk, plan.pk)
        if customer.organization_id != organization_id or customer.organization_id != plan.organization_id:
            raise ValueError("Customer and plan must belong to the same organization.")
        if idempotency_key is not None:
            replay = Subscription.objects.filter(organization_id=organization_id, idempotency_key=idempotency_key).first()
            if replay:
                if (replay.customer_id, replay.plan_id) != (customer.pk, plan.pk):
                    raise SubscriptionConflict("Idempotency key is already bound to another subscription request.")
                replay._idempotent_replay = True
                return replay
        if Subscription.objects.filter(customer=customer, plan=plan).exclude(status=SubscriptionStatus.CANCELED).exists():
            raise SubscriptionConflict("A live subscription already exists for this customer and plan.", code="subscription_exists")
        plan.full_clean(validate_unique=False, validate_constraints=False)
        if plan.status != PlanStatus.ACTIVE:
            raise SubscriptionError(f"Cannot subscribe to a plan with status '{plan.status}'", code="plan_not_active")

        from payments.connections import CONNECTORS, ConnectionUnavailable, PaymentConnection
        selected = PaymentConnection.objects.filter(organization_id=organization_id, active=True).first()
        provider = selected.provider if selected else settings.PAYMENT_PROVIDER
        if not selected and not settings.DEBUG and (not settings.PAYMENT_ALLOW_LEGACY_SANDBOX or (provider == "robokassa" and not settings.ROBOKASSA_TEST_MODE)):
            raise SubscriptionError("Configure a payment connection for this project.")
        if provider not in CONNECTORS:
            raise SubscriptionError("Payment provider is unavailable for this project.")
        if selected:
            try:
                selected.credentials()
            except ConnectionUnavailable:
                raise SubscriptionError("Payment provider is unavailable for this project.") from None
        merchant = selected.merchant_login if selected else settings.ROBOKASSA_MERCHANT_LOGIN
        test_mode = selected.test_mode if selected else settings.ROBOKASSA_TEST_MODE
        if CONNECTORS[provider]["requires_confirmation"]:
            if not selected:
                try:
                    CONNECTORS[provider]["validate_legacy"](merchant, test_mode, organization_id)
                except ValueError:
                    raise SubscriptionError("Payment provider is unavailable for this project.") from None
        try:
            CONNECTORS[provider]["validate_plan"](plan)
        except ValueError as exc:
            raise SubscriptionError(str(exc)) from None
        with entitlement_change(customer.pk, organization_id) as now:
            has_trial = plan.trial_period_days > 0

            subscription = Subscription.objects.create(
                customer=customer,
                plan=plan,
                status=(SubscriptionStatus.TRIAL if has_trial else (
                    SubscriptionStatus.PAYMENT_PENDING if CONNECTORS[provider]["requires_confirmation"] else SubscriptionStatus.ACTIVE
                )),
                payment_connection=selected,
                payment_provider=provider,
                payment_merchant=merchant if CONNECTORS[provider]["requires_confirmation"] else "",
                payment_test_mode=test_mode,
                pending_mrr=monthly_revenue(plan) if CONNECTORS[provider]["requires_confirmation"] and not has_trial else None,
                pending_interval=plan.interval if CONNECTORS[provider]["requires_confirmation"] and not has_trial else "",
                idempotency_key=idempotency_key,
                recognized_mrr=None if has_trial or CONNECTORS[provider]["requires_confirmation"] else monthly_revenue(plan),
                mrr_currency=None if has_trial else plan.currency,
                billing_anchor_day=now.day,
                current_period_start=now,
                current_period_end=(
                    now + timedelta(days=plan.trial_period_days)
                    if has_trial
                    else SubscriptionService._compute_period_end(now, plan)
                ),
            )

            subscription_event(subscription, "subscription.created", "none" if has_trial or CONNECTORS[provider]["requires_confirmation"] else "new")
        InvoiceService.generate_for_subscription(subscription)
        return subscription

    @staticmethod
    def is_due_for_renewal(subscription: Subscription) -> bool:
        return (
            subscription.status == SubscriptionStatus.ACTIVE
            and subscription.current_period_end <= timezone.now()
        )

    @staticmethod
    def is_trial_to_activate(subscription: Subscription) -> bool:
        return subscription.status == SubscriptionStatus.TRIAL

    @staticmethod
    @transaction.atomic
    def activate(subscription: Subscription) -> None:
        # Ends a trial, and only a trial: activation resets the billing period,
        # so letting it run on an OVERDUE subscription would wipe the unpaid
        # period and clear the arrears without anyone paying them. An OVERDUE
        # subscription goes back to ACTIVE only by paying off its invoices.
        subscription = Subscription.objects.select_for_update().select_related("plan").get(pk=subscription.pk)
        if not SubscriptionService.is_trial_to_activate(subscription):
            raise SubscriptionError(f"Cannot activate subscription with status '{subscription.status}'", code="invalid_transition")

        if CONNECTORS[subscription.payment_provider]["requires_confirmation"]:
            try:
                CONNECTORS[subscription.payment_provider]["validate_existing"](subscription)
            except ValueError:
                raise SubscriptionError("Payment provider is unavailable for this project.") from None
            try:
                CONNECTORS[subscription.payment_provider]["validate_plan"](subscription.plan)
            except ValueError as exc:
                raise SubscriptionError(str(exc)) from None
        with entitlement_change(subscription.customer_id, subscription.organization_id) as now:
            target = SubscriptionStatus.PAYMENT_PENDING if CONNECTORS[subscription.payment_provider]["requires_confirmation"] else SubscriptionStatus.ACTIVE
            subscription.transition_to(target)
            start = min(now, subscription.current_period_end)
            subscription.current_period_start = start
            subscription.billing_anchor_day = start.day
            subscription.current_period_end = SubscriptionService._compute_period_end(start, subscription.plan, start.day)
            amount = monthly_revenue(subscription.plan)
            subscription.pending_mrr = amount if target == SubscriptionStatus.PAYMENT_PENDING else None
            subscription.pending_interval = subscription.plan.interval if target == SubscriptionStatus.PAYMENT_PENDING else ""
            subscription.recognized_mrr = None if target == SubscriptionStatus.PAYMENT_PENDING else amount
            subscription.mrr_currency = subscription.plan.currency
            subscription.save(update_fields=[
                "current_period_start", "current_period_end", "billing_anchor_day",
                "recognized_mrr", "pending_mrr", "pending_interval", "mrr_currency", "updated_at",
            ])

            if target == SubscriptionStatus.ACTIVE:
                subscription_event(subscription, "subscription.activated", "new")
            else:
                subscription_event(subscription, "subscription.payment_pending")
        InvoiceService.generate_for_subscription(subscription)

    @staticmethod
    @transaction.atomic
    def mark_overdue(subscription: Subscription) -> None:
        subscription = Subscription.objects.select_for_update().get(pk=subscription.pk)
        if subscription.status not in (SubscriptionStatus.ACTIVE, SubscriptionStatus.PAYMENT_PENDING):
            return
        with entitlement_change(subscription.customer_id, subscription.organization_id):
            subscription.transition_to(SubscriptionStatus.OVERDUE)
            subscription_event(subscription, "subscription.overdue")

    @staticmethod
    def _align_first_payment(subscription: Subscription, invoice) -> None:
        if not CONNECTORS[subscription.payment_provider]["requires_confirmation"] or subscription.recognized_mrr is not None:
            return
        if not subscription.pending_interval or subscription.pending_mrr is None:
            raise SubscriptionError("Initial payment has no billing snapshot.")
        old_start, old_end = invoice.period_start, invoice.period_end
        start = timezone.now()
        end = SubscriptionService._compute_period_end(
            start, subscription.plan, start.day, interval=subscription.pending_interval,
        )
        subscription.current_period_start = start
        subscription.current_period_end = end
        subscription.billing_anchor_day = start.day
        subscription.save(update_fields=[
            "current_period_start", "current_period_end", "billing_anchor_day", "updated_at",
        ])
        invoice.period_start = start
        invoice.period_end = end
        invoice.save(update_fields=["period_start", "period_end", "updated_at"])
        old_dates = f" ({old_start.date()} - {old_end.date()})"
        new_dates = f" ({start.date()} - {end.date()})"
        for line in invoice.lines.all():
            if line.description.endswith(old_dates):
                line.description = line.description.removesuffix(old_dates) + new_dates
                line.save(update_fields=["description"])

    @staticmethod
    @transaction.atomic
    def reactivate(subscription: Subscription) -> None:
        # only OVERDUE -> ACTIVE, and only once no failed invoices are left
        subscription = Subscription.objects.select_for_update().get(pk=subscription.pk)
        first_payment = CONNECTORS[subscription.payment_provider]["requires_confirmation"] and subscription.recognized_mrr is None
        if subscription.status != SubscriptionStatus.OVERDUE and not (
            first_payment and subscription.status == SubscriptionStatus.PAYMENT_PENDING
        ):
            return
        if first_payment and not subscription.invoices.filter(
            status=InvoiceStatus.PAID, payment_attempts__provider=subscription.payment_provider,
            payment_attempts__status="success",
        ).exists():
            return
        blocked_statuses = [InvoiceStatus.FAILED, InvoiceStatus.OVERDUE]
        if CONNECTORS[subscription.payment_provider]["requires_confirmation"]:
            blocked_statuses += [InvoiceStatus.DRAFT, InvoiceStatus.ISSUED]
        if subscription.invoices.filter(status__in=blocked_statuses).exists():
            return
        with entitlement_change(subscription.customer_id, subscription.organization_id):
            try:
                subscription.transition_to(SubscriptionStatus.ACTIVE)
            except InvalidStatusTransition:
                # unreachable under a real lock; without one (sqlite) the newer state wins
                return

            if first_payment:
                subscription.recognized_mrr = subscription.pending_mrr
                subscription.pending_mrr = None
                subscription.pending_interval = ""
                subscription.save(update_fields=["recognized_mrr", "pending_mrr", "pending_interval", "updated_at"])
            subscription_event(subscription, "subscription.activated", "new" if first_payment else "reactivation")

    @staticmethod
    @transaction.atomic
    def cancel(
        subscription: Subscription,
        reason: str = CancellationReason.VOLUNTARY,
    ) -> None:
        subscription = Subscription.objects.select_for_update().get(pk=subscription.pk)
        with entitlement_change(subscription.customer_id, subscription.organization_id):
            movement = "none" if subscription.recognized_mrr is None else "churn"
            subscription.transition_to(SubscriptionStatus.CANCELED)
            subscription.canceled_reason = reason
            subscription.save(update_fields=["canceled_reason", "updated_at"])
            subscription_event(subscription, "subscription.canceled", movement,
                               canceled_reason=reason, canceled_at=subscription.canceled_at.isoformat())
        InvoiceService.cancel_open_for_subscription(subscription)

    @staticmethod
    @transaction.atomic
    def renew(subscription: Subscription) -> None:
        # Locked and rechecked here rather than in the caller: renewing twice
        # bills the customer for a period they already have, and the unique
        # constraint on the invoice period does not catch it because the second
        # renewal moves the period forward.
        subscription = Subscription.objects.select_for_update().select_related("plan").get(pk=subscription.pk)
        if subscription.status != SubscriptionStatus.ACTIVE:
            raise SubscriptionError(f"Cannot renew subscription with status '{subscription.status}'", code="invalid_transition")
        if not SubscriptionService.is_due_for_renewal(subscription):
            raise SubscriptionError("Cannot renew a subscription before its period has ended", code="renewal_not_due")
        if CONNECTORS[subscription.payment_provider]["requires_confirmation"]:
            try:
                CONNECTORS[subscription.payment_provider]["validate_existing"](subscription)
            except ValueError:
                raise SubscriptionError("Payment provider is unavailable for this project.") from None
            if subscription.invoices.exclude(status=InvoiceStatus.PAID).exists():
                raise SubscriptionError("Cannot renew while an invoice remains unpaid.")
            try:
                CONNECTORS[subscription.payment_provider]["validate_plan"](subscription.plan)
            except ValueError as exc:
                raise SubscriptionError(str(exc)) from None

        with entitlement_change(subscription.customer_id, subscription.organization_id):
            anchor_day = subscription.billing_anchor_day or subscription.current_period_start.day
            start = subscription.current_period_end
            subscription.current_period_start = start
            subscription.billing_anchor_day = anchor_day
            subscription.current_period_end = SubscriptionService._compute_period_end(start, subscription.plan, anchor_day)
            subscription.save(update_fields=["current_period_start", "current_period_end", "billing_anchor_day", "updated_at"])

            subscription_event(subscription, "subscription.renewed")
        InvoiceService.generate_for_subscription(subscription)
