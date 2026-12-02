from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("subscriptions", "0004_subscription_billing_anchor_day_and_more")]
    operations = [
        migrations.AddField(
            model_name="subscription",
            name="recognized_mrr",
            field=models.DecimalField(decimal_places=4, editable=False, max_digits=18, null=True),
        ),
        migrations.AddField(
            model_name="subscription",
            name="mrr_currency",
            field=models.CharField(editable=False, max_length=3, null=True),
        ),
    ]
