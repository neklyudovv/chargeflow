from django.db import migrations, models
from django.utils import timezone


def mark_existing_events_processed(apps, schema_editor):
    apps.get_model("events", "OutboxMessage").objects.filter(
        webhook_processed_at__isnull=True,
    ).update(webhook_processed_at=timezone.now())


class Migration(migrations.Migration):
    dependencies = [("events", "0001_initial")]
    operations = [
        migrations.AddField(
            model_name="outboxmessage",
            name="webhook_processed_at",
            field=models.DateTimeField(db_index=True, null=True),
        ),
        migrations.RunPython(mark_existing_events_processed, migrations.RunPython.noop),
    ]
