from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("invoices", "0004_invoice_attempt_count_invoice_first_failed_at_and_more")]
    operations = [
        migrations.AddField(
            model_name="invoice",
            name="payment_failed_notification_at",
            field=models.DateTimeField(editable=False, null=True),
        ),
        migrations.AddField(
            model_name="invoice",
            name="update_card_notification_at",
            field=models.DateTimeField(editable=False, null=True),
        ),
    ]
