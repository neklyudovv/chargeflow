from django.db import migrations, models


def archive_retained_events(apps, schema_editor):
    OutboxMessage = apps.get_model("events", "OutboxMessage")
    AnalyticsFact = apps.get_model("events", "AnalyticsFact")
    batch = []
    for row in OutboxMessage.objects.order_by("id").iterator(chunk_size=500):
        batch.append(AnalyticsFact(
            event_id=row.event_id,
            event_type=row.event_type,
            schema_version=row.schema_version,
            organization_id=row.organization_id,
            occurred_at=row.occurred_at,
            payload=row.payload,
        ))
        if len(batch) == 500:
            AnalyticsFact.objects.bulk_create(batch)
            batch.clear()
    if batch:
        AnalyticsFact.objects.bulk_create(batch)


class Migration(migrations.Migration):
    dependencies = [("events", "0003_notification_fanout_state")]
    operations = [
        migrations.CreateModel(
            name="AnalyticsFact",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("event_id", models.UUIDField(editable=False, unique=True)),
                ("event_type", models.CharField(max_length=64)),
                ("schema_version", models.PositiveSmallIntegerField(default=1)),
                ("organization_id", models.BigIntegerField()),
                ("payload", models.JSONField()),
                ("occurred_at", models.DateTimeField()),
            ],
            options={
                "indexes": [
                    models.Index(fields=["organization_id", "occurred_at", "id"], name="analytics_fact_replay_idx"),
                ],
            },
        ),
        migrations.RunPython(archive_retained_events, migrations.RunPython.noop),
    ]
