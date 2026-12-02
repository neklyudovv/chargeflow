import django.db.models.deletion
import uuid

from django.db import migrations, models


class Migration(migrations.Migration):
    initial = True
    dependencies = [
        ("accounts", "0006_customer_provider_tokens"),
        ("events", "0002_webhook_fanout_state"),
    ]
    operations = [
        migrations.CreateModel(
            name="WebhookEndpoint",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("url", models.URLField(max_length=2048)),
                ("event_types", models.JSONField()),
                ("signing_secret", models.CharField(max_length=128)),
                ("enabled", models.BooleanField(default=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("organization", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="webhook_endpoints", to="accounts.organization")),
            ],
        ),
        migrations.CreateModel(
            name="WebhookDelivery",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("event_id", models.UUIDField()),
                ("event_type", models.CharField(max_length=64)),
                ("body", models.BinaryField()),
                ("status", models.CharField(choices=[("pending", "Pending"), ("in_flight", "In flight"), ("succeeded", "Succeeded"), ("failed", "Failed")], default="pending", max_length=16)),
                ("attempts", models.PositiveIntegerField(default=0)),
                ("cycle_attempts", models.PositiveIntegerField(default=0)),
                ("next_attempt_at", models.DateTimeField()),
                ("locked_until", models.DateTimeField(null=True)),
                ("lease_token", models.UUIDField(null=True)),
                ("last_status_code", models.PositiveSmallIntegerField(null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("completed_at", models.DateTimeField(null=True)),
                ("endpoint", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="deliveries", to="webhooks.webhookendpoint")),
                ("outbox_message", models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="webhook_deliveries", to="events.outboxmessage")),
                ("organization", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="webhook_deliveries", to="accounts.organization")),
            ],
            options={
                "indexes": [models.Index(fields=["status", "next_attempt_at"], name="webhook_due_idx"), models.Index(fields=["organization", "-created_at", "-id"], name="webhook_org_log_idx")],
                "constraints": [models.UniqueConstraint(fields=("endpoint", "event_id"), name="unique_webhook_endpoint_event")],
            },
        ),
        migrations.CreateModel(
            name="WebhookAttempt",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("number", models.PositiveIntegerField()),
                ("started_at", models.DateTimeField()),
                ("completed_at", models.DateTimeField(null=True)),
                ("outcome", models.CharField(blank=True, max_length=24)),
                ("status_code", models.PositiveSmallIntegerField(null=True)),
                ("delivery", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="attempt_log", to="webhooks.webhookdelivery")),
            ],
            options={"constraints": [models.UniqueConstraint(fields=("delivery", "number"), name="unique_webhook_attempt_number")]},
        ),
    ]
