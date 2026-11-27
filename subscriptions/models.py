from django.db import models

from subscriptions.domain.models import Subscription, SubscriptionStatus  # noqa: F401


class EntitlementBoundary(models.Model):
    customer = models.OneToOneField("accounts.Customer", on_delete=models.CASCADE, primary_key=True)
    next_at = models.DateTimeField(null=True, db_index=True)
