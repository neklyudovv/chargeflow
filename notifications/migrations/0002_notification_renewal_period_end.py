from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("notifications", "0001_initial")]
    operations = [
        migrations.AddField(
            model_name="notification",
            name="renewal_period_end",
            field=models.DateTimeField(null=True),
        ),
    ]
