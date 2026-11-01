from django.db import models
from django.utils import timezone


class Notification(models.Model):
    class Kind(models.TextChoices):
        PAYMENT_FAILED = "payment_failed", "Payment failed"
        UPDATE_CARD = "update_card", "Update card"
        RENEWAL_SOON = "renewal_soon", "Renewal soon"
        CLOSED = "closed", "Closed"

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        SENDING = "sending", "Sending"
        SENT = "sent", "Sent"
        FAILED = "failed", "Failed"
        UNKNOWN = "unknown", "Unknown"

    organization_id = models.BigIntegerField()
    customer_id = models.BigIntegerField()
    invoice_id = models.BigIntegerField(null=True)
    subscription_id = models.BigIntegerField(null=True)
    renewal_period_end = models.DateTimeField(null=True)
    kind = models.CharField(max_length=32, choices=Kind.choices)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    attempts = models.PositiveIntegerField(default=0)
    next_attempt_at = models.DateTimeField(default=timezone.now)
    created_at = models.DateTimeField(auto_now_add=True)
    claimed_at = models.DateTimeField(null=True)
    completed_at = models.DateTimeField(null=True)

    class Meta:
        indexes = [models.Index(fields=["status", "created_at"], name="notification_work_idx")]
