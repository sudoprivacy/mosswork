from django.db import migrations, models


def drop_duplicate_policies(apps, schema_editor):
    """Collapse rows created before the unique index, keeping the highest version."""
    ReviewPolicy = apps.get_model("enterprise", "ReviewPolicy")
    keep = list(
        ReviewPolicy.objects.order_by("-policy_version", "-id").values_list("pk", flat=True)
    )
    ReviewPolicy.objects.filter(pk__in=keep[1:]).delete()


class Migration(migrations.Migration):

    dependencies = [
        ("enterprise", "0008_review"),
    ]

    operations = [
        migrations.RunPython(drop_duplicate_policies, migrations.RunPython.noop),
        migrations.AddField(
            model_name="reviewpolicy",
            name="singleton",
            field=models.BooleanField(default=True, unique=True),
        ),
    ]
