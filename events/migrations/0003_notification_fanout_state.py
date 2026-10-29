from django.db import migrations, models
from django.utils import timezone


def mark_existing_events_processed(apps, schema_editor):
    apps.get_model("events", "OutboxMessage").objects.filter(
        notification_processed_at__isnull=True,
    ).update(notification_processed_at=timezone.now())


class Migration(migrations.Migration):
    dependencies = [("events", "0002_webhook_fanout_state")]
    operations = [
        migrations.AddField(
            model_name="outboxmessage",
            name="notification_processed_at",
            field=models.DateTimeField(db_index=True, null=True),
        ),
        migrations.RunPython(mark_existing_events_processed, migrations.RunPython.noop),
    ]
