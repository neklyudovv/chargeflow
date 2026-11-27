from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("subscriptions", "0005_subscription_mrr_basis")]

    operations = [
        migrations.CreateModel(
            name="EntitlementBoundary",
            fields=[
                ("customer", models.OneToOneField(
                    on_delete=django.db.models.deletion.CASCADE, primary_key=True,
                    serialize=False, to="accounts.customer",
                )),
                ("next_at", models.DateTimeField(db_index=True, null=True)),
            ],
        ),
        migrations.RunSQL(
            """
            INSERT INTO subscriptions_entitlementboundary (customer_id, next_at)
            SELECT customer_id, MIN(CASE WHEN current_period_start > CURRENT_TIMESTAMP
                                         THEN current_period_start ELSE current_period_end END)
            FROM subscriptions_subscription
            WHERE status IN ('active', 'trial') AND current_period_end > CURRENT_TIMESTAMP
            GROUP BY customer_id
            """,
            reverse_sql=migrations.RunSQL.noop,
        ),
    ]
