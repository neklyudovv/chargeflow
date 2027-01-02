from django.core.exceptions import ValidationError
from django.db import connection, models, transaction
from django.utils import timezone

from accounts.models import Customer
from plans.models import Plan


class SubscriptionStatus(models.TextChoices):
    TRIAL = "trial", "Trial"
    ACTIVE = "active", "Active"
    PAYMENT_PENDING = "payment_pending", "Payment pending"
    OVERDUE = "overdue", "Overdue"
    CANCELED = "canceled", "Canceled"


class CancellationReason(models.TextChoices):
    VOLUNTARY = "voluntary", "Voluntary"
    NON_PAYMENT = "non_payment", "Non-payment"


SUBSCRIPTION_TRANSITIONS: dict[str, set[str]] = {
    SubscriptionStatus.TRIAL: {SubscriptionStatus.ACTIVE, SubscriptionStatus.PAYMENT_PENDING, SubscriptionStatus.CANCELED},
    SubscriptionStatus.PAYMENT_PENDING: {SubscriptionStatus.ACTIVE, SubscriptionStatus.OVERDUE, SubscriptionStatus.CANCELED},
    SubscriptionStatus.ACTIVE: {SubscriptionStatus.OVERDUE, SubscriptionStatus.CANCELED},
    SubscriptionStatus.OVERDUE: {SubscriptionStatus.ACTIVE, SubscriptionStatus.CANCELED},
    SubscriptionStatus.CANCELED: set(),
}


class InvalidStatusTransition(Exception):
    code = "invalid_transition"


class Subscription(models.Model):
    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE)

    customer = models.ForeignKey(
        Customer, on_delete=models.CASCADE, related_name="subscriptions"
    )
    plan = models.ForeignKey(
        Plan, on_delete=models.PROTECT, related_name="subscriptions"
    )
    status = models.CharField(
        max_length=20,
        choices=SubscriptionStatus.choices,
        default=SubscriptionStatus.TRIAL,
    )
    current_period_start = models.DateTimeField()
    current_period_end = models.DateTimeField()
    payment_connection = models.ForeignKey("payments.PaymentConnection", null=True, on_delete=models.PROTECT, editable=False)
    payment_provider = models.CharField(max_length=50, default="mock", editable=False)
    payment_merchant = models.CharField(max_length=255, blank=True, default="", editable=False)
    payment_test_mode = models.BooleanField(default=True, editable=False)
    pending_interval = models.CharField(max_length=20, blank=True, default="", editable=False)
    pending_mrr = models.DecimalField(max_digits=18, decimal_places=4, null=True, editable=False)
    recognized_mrr = models.DecimalField(max_digits=18, decimal_places=4, null=True, editable=False)
    mrr_currency = models.CharField(max_length=3, null=True, editable=False)
    billing_anchor_day = models.PositiveSmallIntegerField(null=True, blank=True)
    idempotency_key = models.CharField(max_length=255, null=True, blank=True)
    canceled_at = models.DateTimeField(null=True, blank=True)
    canceled_reason = models.CharField(
        max_length=20, choices=CancellationReason.choices, null=True, blank=True
    )
    closed_notification_at = models.DateTimeField(null=True, editable=False)
    renewal_notification_period_end = models.DateTimeField(null=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = "subscriptions"
        constraints = [
            models.UniqueConstraint(
                fields=["customer", "plan"],
                condition=models.Q(status__in=["trial", "active", "overdue", "payment_pending"]),
                name="one_live_subscription_per_customer_plan",
            ),
            models.UniqueConstraint(
                fields=["organization", "idempotency_key"],
                name="unique_project_subscription_key",
            ),
        ]

    def clean(self):
        if self.customer_id is None or self.plan_id is None:
            return
        organization_id = Customer.objects.values_list("organization_id", flat=True).get(pk=self.customer_id)
        if Plan.objects.values_list("organization_id", flat=True).get(pk=self.plan_id) != organization_id:
            raise ValidationError("Customer and plan must belong to the same organization.")
        if self.organization_id is not None and self.organization_id != organization_id:
            raise ValidationError("Organization must match the parent record.")
        if self.pk:
            original = Subscription.objects.filter(pk=self.pk).values(
                "organization_id", "payment_provider", "payment_merchant", "payment_test_mode", "payment_connection_id",
            ).first()
            if original and original["organization_id"] != organization_id:
                raise ValidationError("Cannot move a billing record to another organization.")
            if original and (
                original["payment_connection_id"] != self.payment_connection_id
                or original["payment_provider"] != self.payment_provider
                or original["payment_merchant"] != self.payment_merchant
                or original["payment_test_mode"] != self.payment_test_mode
            ):
                raise ValidationError("Subscription payment configuration is immutable.")
        self.organization_id = organization_id

    @staticmethod
    def lock_parents(customer_id, plan_id):
        # shared locks permit sibling subscriptions but exclude parent organization moves
        with connection.cursor() as cursor:
            cursor.execute("SELECT id FROM accounts_customer WHERE id = %s FOR SHARE", [customer_id])
            cursor.execute("SELECT id FROM plans_plan WHERE id = %s FOR SHARE", [plan_id])
        return Customer.objects.get(pk=customer_id), Plan.objects.get(pk=plan_id)

    @transaction.atomic
    def save(self, *args, **kwargs):
        persisted_parents = None
        if self.pk:
            # existing rows lock before parents to match lifecycle services
            persisted_parents = (
                Subscription.objects.select_for_update()
                .filter(pk=self.pk)
                .values_list("customer_id", "plan_id")
                .first()
            )
        if persisted_parents != (self.customer_id, self.plan_id):
            self.lock_parents(self.customer_id, self.plan_id)
        self.clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.customer} - {self.plan} ({self.status})"

    def transition_to(self, new_status: str) -> None:
        from payments.connections import CONNECTORS

        allowed = SUBSCRIPTION_TRANSITIONS.get(self.status, set())
        if (
            new_status not in allowed
            or (SubscriptionStatus.PAYMENT_PENDING in (self.status, new_status) and not CONNECTORS[self.payment_provider]["requires_confirmation"])
        ):
            raise InvalidStatusTransition(
                f"Cannot transition from '{self.status}' to '{new_status}'"
            )
        fields = {"status": new_status, "updated_at": timezone.now()}
        if new_status == SubscriptionStatus.CANCELED:
            fields["canceled_at"] = fields["updated_at"]
        # compare-and-set: refuse a row that moved since it was read
        if not Subscription.objects.filter(pk=self.pk, status=self.status).update(**fields):
            raise InvalidStatusTransition(
                f"Subscription changed from '{self.status}' underneath the transition to '{new_status}'"
            )
        for name, value in fields.items():
            setattr(self, name, value)
