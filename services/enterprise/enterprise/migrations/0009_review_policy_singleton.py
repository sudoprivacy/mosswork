from django.db import migrations, models
from django.utils import timezone

COMPARE_FIELDS = (
    "earliest_from",
    "enabled_at",
    "policy_version",
    "notice_zh",
    "notice_en",
    "contact",
    "include_hidden",
)


def drop_duplicate_policies(apps, schema_editor):
    """Collapse rows created before the unique index, keeping the row the runtime grant check picks.

    The grant check reads the lowest-pk enabled row, so keeping any other row would silently
    change the live policy. Rows differing in content are logged before deletion.
    """
    ReviewPolicy = apps.get_model("enterprise", "ReviewPolicy")
    keep = (
        ReviewPolicy.objects.filter(enabled_at__lte=timezone.now()).order_by("pk").first()
        or ReviewPolicy.objects.order_by("pk").first()
    )
    if not keep:
        return
    dupes = list(ReviewPolicy.objects.exclude(pk=keep.pk))
    if not dupes:
        return
    ReviewAudit = apps.get_model("enterprise", "ReviewAudit")
    for row in dupes:
        if any(getattr(row, field) != getattr(keep, field) for field in COMPARE_FIELDS):
            ReviewAudit.objects.create(
                operator_id=0,
                kind="policy",
                result="duplicate-dropped",
                policy_version=row.policy_version,
                page_desc=(f"pk={row.pk} earliest={row.earliest_from} "
                           f"hidden={row.include_hidden}")[:100],
            )
    ReviewPolicy.objects.filter(pk__in=[row.pk for row in dupes]).delete()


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
