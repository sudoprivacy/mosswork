from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.db.migrations.loader import MigrationLoader
from django.db.models import F

from enterprise.models import Audit, ReviewPolicy


def review_audit_at_0008():
    """ReviewAudit as of migration 0008 — the schema this command runs against."""
    loader = MigrationLoader(connection)
    return loader.project_state(("enterprise", "0008_review")).apps.get_model(
        "enterprise", "ReviewAudit"
    )


class Command(BaseCommand):
    help = "迁移中止后人工核定保留的查阅策略行（部署运维受控命令）。"

    def add_arguments(self, parser):
        parser.add_argument("--pk", type=int, required=True)
        parser.add_argument("--by", type=int, required=True)

    def handle(self, *args, **options):
        # The database sits at migration 0008 here: the current model's
        # singleton column and the 0010 audit columns must stay out of the SQL.
        rows = list(ReviewPolicy.objects.defer("singleton").order_by("pk"))
        keep = next((row for row in rows if row.pk == options["pk"]), None)
        if keep is None:
            raise CommandError(f"未找到主键为 {options['pk']} 的查阅策略行。")
        dupes = [row for row in rows if row.pk != keep.pk]
        if not dupes:
            self.stdout.write("仅存在一行查阅策略，无需核定。")
            return
        review_audit = review_audit_at_0008()
        # Bump the version when the kept row widens what any dropped row allowed,
        # so employees see the notice for the newly effective scope again.
        widened = any(
            keep.earliest_from < row.earliest_from
            or (keep.include_hidden and not row.include_hidden)
            for row in dupes
        )
        with transaction.atomic():
            for row in dupes:
                review_audit.objects.create(
                    operator_id=options["by"],
                    kind="policy",
                    result="manual-dropped",
                    policy_version=row.policy_version,
                    page_desc=(
                        f"pk={row.pk} earliest={row.earliest_from} "
                        f"hidden={row.include_hidden}"
                    )[:100],
                )
            ReviewPolicy.objects.filter(pk__in=[row.pk for row in dupes]).delete()
            version = keep.policy_version
            if widened:
                version += 1
                ReviewPolicy.objects.filter(pk=keep.pk).update(
                    policy_version=F("policy_version") + 1
                )
                review_audit.objects.create(
                    operator_id=options["by"],
                    kind="policy",
                    result="manual-selected",
                    policy_version=version,
                    page_desc=f"pk={keep.pk} 范围扩大，版本递增至 v{version}"[:100],
                )
            Audit.objects.create(
                actor=options["by"],
                action="核定对话查阅策略",
                target=f"保留策略 pk={keep.pk}，删除 {len(dupes)} 行冲突策略",
            )
        self.stdout.write(
            f"已核定保留策略 pk={keep.pk}，删除 {len(dupes)} 行冲突策略。"
            + (f"查阅范围扩大，policy_version 递增至 {version}。" if widened else "")
        )
