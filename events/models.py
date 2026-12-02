import uuid

from django.db import models
from django.utils import timezone


class OutboxMessage(models.Model):
    event_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    event_type = models.CharField(max_length=64)
    schema_version = models.PositiveSmallIntegerField(default=1)
    organization_id = models.BigIntegerField()
    payload = models.JSONField()
    occurred_at = models.DateTimeField(default=timezone.now)
    published_at = models.DateTimeField(null=True, db_index=True)
    webhook_processed_at = models.DateTimeField(null=True, db_index=True)
    notification_processed_at = models.DateTimeField(null=True, db_index=True)
    attempts = models.PositiveIntegerField(default=0)

    class Meta:
        indexes = [
            models.Index(fields=["id"], condition=models.Q(published_at__isnull=True), name="outbox_unpublished_idx"),
            models.Index(fields=["organization_id", "-occurred_at", "-id"], name="outbox_org_log_idx"),
        ]


class AnalyticsFact(models.Model):
    event_id = models.UUIDField(unique=True, editable=False)
    event_type = models.CharField(max_length=64)
    schema_version = models.PositiveSmallIntegerField(default=1)
    organization_id = models.BigIntegerField()
    payload = models.JSONField()
    occurred_at = models.DateTimeField()

    class Meta:
        indexes = [
            models.Index(fields=["organization_id", "occurred_at", "id"], name="analytics_fact_replay_idx"),
        ]
