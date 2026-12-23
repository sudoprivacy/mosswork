from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("enterprise", "0009_review_policy_singleton"),
    ]

    operations = [
        migrations.AddField(
            model_name="reviewaudit",
            name="first_run_id",
            field=models.UUIDField(null=True, blank=True),
        ),
        migrations.AddField(
            model_name="reviewaudit",
            name="last_run_id",
            field=models.UUIDField(null=True, blank=True),
        ),
    ]
