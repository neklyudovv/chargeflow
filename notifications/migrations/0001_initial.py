from django.db import migrations, models


class Migration(migrations.Migration):
    initial = True
    dependencies = [
        ("events", "0003_notification_fanout_state"),
        ("invoices", "0005_notification_markers"),
        ("subscriptions", "0007_notification_markers"),
    ]
    operations = [
        migrations.CreateModel(
            name="Notification",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("organization_id", models.BigIntegerField()),
                ("customer_id", models.BigIntegerField()),
                ("invoice_id", models.BigIntegerField(null=True)),
                ("subscription_id", models.BigIntegerField(null=True)),
                ("kind", models.CharField(choices=[("payment_failed", "Payment failed"), ("update_card", "Update card"), ("renewal_soon", "Renewal soon"), ("closed", "Closed")], max_length=32)),
                ("status", models.CharField(choices=[("pending", "Pending"), ("sending", "Sending"), ("sent", "Sent"), ("failed", "Failed"), ("unknown", "Unknown")], default="pending", max_length=16)),
                ("attempts", models.PositiveIntegerField(default=0)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("claimed_at", models.DateTimeField(null=True)),
                ("completed_at", models.DateTimeField(null=True)),
            ],
            options={"indexes": [models.Index(fields=["status", "created_at"], name="notification_work_idx")]},
        ),
    ]
