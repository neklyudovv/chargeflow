import smtplib
from datetime import timedelta

from django.conf import settings
from django.core.mail import EmailMessage, get_connection
from django.db import transaction
from django.db.models import F
from django.template.loader import render_to_string
from django.utils import timezone

from events.models import OutboxMessage
from invoices.domain.models import Invoice, InvoiceStatus
from notifications.models import Notification
from subscriptions.domain.models import Subscription, SubscriptionStatus


def prepare_notifications():
    if not settings.NOTIFICATIONS_ENABLED:
        OutboxMessage.objects.filter(notification_processed_at__isnull=True).update(
            notification_processed_at=timezone.now(),
        )
        return 0

    now = timezone.now()
    Notification.objects.filter(
        status=Notification.Status.SENDING,
        claimed_at__lte=now - timedelta(seconds=settings.NOTIFICATION_CLAIM_TIMEOUT_SECONDS),
    ).update(status=Notification.Status.UNKNOWN, completed_at=now)

    prepared = 0
    for _ in range(settings.NOTIFICATION_BATCH_SIZE):
        with transaction.atomic():
            event = OutboxMessage.objects.select_for_update(skip_locked=True).filter(
                notification_processed_at__isnull=True,
            ).order_by("id").first()
            if event is None:
                break
            payload = event.payload if isinstance(event.payload, dict) else {}
            if event.event_type == "invoice.failed" and payload.get("dunning_attempt") in (0, 1):
                invoice = Invoice.objects.select_for_update(of=("self",)).filter(
                    pk=payload.get("invoice_id"),
                    organization_id=event.organization_id,
                    subscription__organization_id=event.organization_id,
                    subscription__customer__organization_id=event.organization_id,
                    status__in=[InvoiceStatus.FAILED, InvoiceStatus.OVERDUE],
                ).first()
                if invoice is not None:
                    kind = Notification.Kind.PAYMENT_FAILED if payload["dunning_attempt"] == 0 else Notification.Kind.UPDATE_CARD
                    marker = "payment_failed_notification_at" if kind == Notification.Kind.PAYMENT_FAILED else "update_card_notification_at"
                    if getattr(invoice, marker) is None:
                        Notification.objects.create(
                            organization_id=invoice.organization_id,
                            customer_id=invoice.subscription.customer_id,
                            invoice_id=invoice.pk,
                            subscription_id=invoice.subscription_id,
                            kind=kind,
                        )
                        setattr(invoice, marker, now)
                        invoice.save(update_fields=[marker, "updated_at"])
                        prepared += 1
            elif event.event_type == "subscription.canceled":
                subscription = Subscription.objects.select_for_update(of=("self",)).filter(
                    pk=payload.get("subscription_id"),
                    organization_id=event.organization_id,
                    customer__organization_id=event.organization_id,
                    status=SubscriptionStatus.CANCELED,
                ).first()
                if subscription is not None and subscription.closed_notification_at is None:
                    Notification.objects.create(
                        organization_id=subscription.organization_id,
                        customer_id=subscription.customer_id,
                        subscription_id=subscription.pk,
                        kind=Notification.Kind.CLOSED,
                    )
                    subscription.closed_notification_at = now
                    subscription.save(update_fields=["closed_notification_at", "updated_at"])
                    prepared += 1
            event.notification_processed_at = now
            event.save(update_fields=["notification_processed_at"])

    window_end = now + timedelta(days=3)
    for _ in range(settings.NOTIFICATION_BATCH_SIZE - prepared):
        with transaction.atomic():
            subscription = Subscription.objects.select_for_update(skip_locked=True, of=("self",)).filter(
                status=SubscriptionStatus.ACTIVE,
                current_period_end__gt=now,
                current_period_end__lte=window_end,
                customer__organization_id=F("organization_id"),
            ).exclude(
                renewal_notification_period_end=F("current_period_end"),
            ).order_by("current_period_end", "pk").first()
            if subscription is None:
                break
            Notification.objects.create(
                organization_id=subscription.organization_id,
                customer_id=subscription.customer_id,
                subscription_id=subscription.pk,
                renewal_period_end=subscription.current_period_end,
                kind=Notification.Kind.RENEWAL_SOON,
            )
            subscription.renewal_notification_period_end = subscription.current_period_end
            subscription.save(update_fields=["renewal_notification_period_end", "updated_at"])
            prepared += 1
    return prepared


def deliver(notification_id):
    if transaction.get_connection().in_atomic_block:
        raise RuntimeError("Notification delivery cannot run inside a transaction")
    if not settings.NOTIFICATIONS_ENABLED:
        return False
    now = timezone.now()
    with transaction.atomic():
        notification = Notification.objects.select_for_update().filter(pk=notification_id).first()
        if (
            notification is None
            or notification.status != Notification.Status.PENDING
            or notification.next_attempt_at > now
        ):
            return False
        if notification.attempts >= settings.NOTIFICATION_MAX_ATTEMPTS:
            notification.status = Notification.Status.FAILED
            notification.completed_at = now
            notification.save(update_fields=["status", "completed_at"])
            return False
        notification.status = Notification.Status.SENDING
        notification.attempts += 1
        notification.claimed_at = now
        notification.save(update_fields=["status", "attempts", "claimed_at"])

    context = None
    if notification.kind in (Notification.Kind.PAYMENT_FAILED, Notification.Kind.UPDATE_CARD):
        invoice = Invoice.objects.select_related("subscription__customer", "subscription__plan").filter(
            pk=notification.invoice_id,
            organization_id=notification.organization_id,
            subscription_id=notification.subscription_id,
            subscription__organization_id=notification.organization_id,
            subscription__customer_id=notification.customer_id,
            subscription__customer__organization_id=notification.organization_id,
            status__in=[InvoiceStatus.FAILED, InvoiceStatus.OVERDUE],
        ).first()
        if invoice is not None:
            context = {
                "email": invoice.subscription.customer.email,
                "customer_name": invoice.subscription.customer.name,
                "plan_name": invoice.subscription.plan.name,
            }
    else:
        statuses = [SubscriptionStatus.CANCELED] if notification.kind == Notification.Kind.CLOSED else [SubscriptionStatus.ACTIVE]
        subscription = Subscription.objects.select_related("customer", "plan").filter(
            pk=notification.subscription_id,
            organization_id=notification.organization_id,
            customer_id=notification.customer_id,
            customer__organization_id=notification.organization_id,
            status__in=statuses,
        ).first()
        if subscription is not None and notification.kind == Notification.Kind.RENEWAL_SOON:
            current = timezone.now()
            if not current < subscription.current_period_end <= current + timedelta(days=3):
                subscription = None
            elif notification.renewal_period_end != subscription.current_period_end:
                subscription = None
        if subscription is not None:
            context = {
                "email": subscription.customer.email,
                "customer_name": subscription.customer.name,
                "plan_name": subscription.plan.name,
            }
    if context is None:
        Notification.objects.filter(pk=notification.pk, status=Notification.Status.SENDING).update(
            status=Notification.Status.FAILED, completed_at=timezone.now(),
        )
        return False

    subject = render_to_string(f"notifications/{notification.kind}_subject.txt", context).strip()
    body = render_to_string(f"notifications/{notification.kind}.txt", context).strip()
    outcome = Notification.Status.SENT
    try:
        connection = get_connection(fail_silently=False)
        message = EmailMessage(
            subject=subject,
            body=body,
            from_email=settings.DEFAULT_FROM_EMAIL,
            to=[context["email"]],
            connection=connection,
        )
        if connection.send_messages([message]) != 1:
            outcome = Notification.Status.FAILED
    except Exception as exc:
        code = None
        if type(exc) in (
            smtplib.SMTPConnectError,
            smtplib.SMTPHeloError,
            smtplib.SMTPAuthenticationError,
            smtplib.SMTPSenderRefused,
            smtplib.SMTPDataError,
        ):
            code = exc.smtp_code
        elif isinstance(exc, smtplib.SMTPRecipientsRefused) and len(exc.recipients) == 1:
            refusal = next(iter(exc.recipients.values()))
            if isinstance(refusal, tuple) and len(refusal) == 2:
                code = refusal[0]
        if isinstance(code, int) and not isinstance(code, bool) and 400 <= code < 500:
            if notification.attempts < settings.NOTIFICATION_MAX_ATTEMPTS:
                Notification.objects.filter(pk=notification.pk, status=Notification.Status.SENDING).update(
                    status=Notification.Status.PENDING,
                    next_attempt_at=timezone.now() + timedelta(
                        seconds=settings.NOTIFICATION_RETRY_DELAYS[notification.attempts - 1],
                    ),
                    completed_at=None,
                )
                return False
            outcome = Notification.Status.FAILED
        elif isinstance(code, int) and not isinstance(code, bool) and 500 <= code < 600:
            outcome = Notification.Status.FAILED
        else:
            outcome = Notification.Status.UNKNOWN
    Notification.objects.filter(pk=notification.pk, status=Notification.Status.SENDING).update(
        status=outcome,
        completed_at=timezone.now(),
    )
    return outcome == Notification.Status.SENT
