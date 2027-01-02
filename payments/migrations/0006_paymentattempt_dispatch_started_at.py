from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('payments', '0005_payment_gateway'),
    ]

    operations = [
        migrations.AddField(
            model_name='paymentattempt',
            name='dispatch_started_at',
            field=models.DateTimeField(editable=False, null=True),
        ),
    ]
