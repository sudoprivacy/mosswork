from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.db.migrations.loader import MigrationLoader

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
        # Everything runs in one transaction with the candidate rows locked
        # (SELECT ... FOR UPDATE on PostgreSQL), so a concurrent ruling either
        # waits and re-reads the settled state or aborts as stale — it can
        # never delete the row the other ruling chose to keep.
        with transaction.atomic():
            rows = list(
                ReviewPolicy.objects.defer("singleton")
                .select_for_update()
                .order_by("pk")
            )
            keep = next((row for row in rows if row.pk == options["pk"]), None)
            if keep is None:
                raise CommandError(
                    f"未找到主键为 {options['pk']} 的查阅策略行"
                    "（可能已被其他核定操作处理）。"
                )
            dupes = [row for row in rows if row.pk != keep.pk]
            if not dupes:
                self.stdout.write("仅存在一行查阅策略，无需核定。")
                return
            review_audit = review_audit_at_0008()
            # A manual ruling always settles a real content conflict, so the
            # employee notice may have changed either way — bump past every
            # candidate version so per-version read-state keys never collide.
            version = max(row.policy_version for row in rows) + 1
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
            ReviewPolicy.objects.filter(pk=keep.pk).update(policy_version=version)
            review_audit.objects.create(
                operator_id=options["by"],
                kind="policy",
                result="manual-selected",
                policy_version=version,
                page_desc=f"pk={keep.pk} 人工核定保留，版本递增至 v{version}"[:100],
            )
            Audit.objects.create(
                actor=options["by"],
                action="核定对话查阅策略",
                target=f"保留策略 pk={keep.pk}，删除 {len(dupes)} 行冲突策略",
            )
        self.stdout.write(
            f"已核定保留策略 pk={keep.pk}，删除 {len(dupes)} 行冲突策略，"
            f"policy_version 递增至 {version}。"
        )
