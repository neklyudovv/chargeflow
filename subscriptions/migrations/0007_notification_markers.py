from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("subscriptions", "0006_entitlement_boundary")]
    operations = [
        migrations.AddField(
            model_name="subscription",
            name="closed_notification_at",
            field=models.DateTimeField(editable=False, null=True),
        ),
        migrations.AddField(
            model_name="subscription",
            name="renewal_notification_period_end",
            field=models.DateTimeField(editable=False, null=True),
        ),
    ]
