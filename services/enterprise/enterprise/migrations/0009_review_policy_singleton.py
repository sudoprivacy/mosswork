from django.db import migrations, models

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
    """Collapse identical pre-index rows; abort on real conflicts for manual ruling.

    Which duplicate survives changes the live policy, so the migration never
    picks between differing rows by itself — it stops and asks the operator to
    run select_review_policy, then re-run migrate. Identical rows are collapsed
    to the lowest pk because either choice leaves the policy unchanged.
    """
    ReviewPolicy = apps.get_model("enterprise", "ReviewPolicy")
    rows = list(ReviewPolicy.objects.order_by("pk"))
    if len(rows) <= 1:
        return
    keep, dupes = rows[0], rows[1:]
    if any(
        any(getattr(row, field) != getattr(keep, field) for field in COMPARE_FIELDS)
        for row in dupes
    ):
        detail = "; ".join(
            f"pk={row.pk} enabled={row.enabled_at} earliest={row.earliest_from}"
            f" hidden={row.include_hidden} v{row.policy_version}"
            for row in rows
        )
        raise RuntimeError(
            "检测到内容不一致的重复查阅策略，为避免静默改变查阅范围已中止迁移："
            f"{detail}。请先运行 select_review_policy --pk <保留行主键> --by <操作人ID>"
            " 核定保留行后，再重新执行 migrate。"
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
