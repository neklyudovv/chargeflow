from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0006_customer_provider_tokens'),
        ('plans', '0002_alter_plan_currency_alter_plan_price_and_more'),
        ('subscriptions', '0007_notification_markers'),
    ]

    operations = [
        migrations.RemoveConstraint(
            model_name='subscription',
            name='one_live_subscription_per_customer_plan',
        ),
        migrations.AddField(
            model_name='subscription',
            name='payment_merchant',
            field=models.CharField(blank=True, default='', editable=False, max_length=255),
        ),
        migrations.AddField(
            model_name='subscription',
            name='payment_provider',
            field=models.CharField(default='mock', editable=False, max_length=50),
        ),
        migrations.AddField(
            model_name='subscription',
            name='payment_test_mode',
            field=models.BooleanField(default=True, editable=False),
        ),
        migrations.AddField(
            model_name='subscription',
            name='pending_interval',
            field=models.CharField(blank=True, default='', editable=False, max_length=20),
        ),
        migrations.AddField(
            model_name='subscription',
            name='pending_mrr',
            field=models.DecimalField(decimal_places=4, editable=False, max_digits=18, null=True),
        ),
        migrations.AlterField(
            model_name='subscription',
            name='status',
            field=models.CharField(choices=[('trial', 'Trial'), ('active', 'Active'), ('payment_pending', 'Payment pending'), ('overdue', 'Overdue'), ('canceled', 'Canceled')], default='trial', max_length=20),
        ),
        migrations.AddConstraint(
            model_name='subscription',
            constraint=models.UniqueConstraint(condition=models.Q(('status__in', ['trial', 'active', 'overdue', 'payment_pending'])), fields=('customer', 'plan'), name='one_live_subscription_per_customer_plan'),
        ),
    ]
