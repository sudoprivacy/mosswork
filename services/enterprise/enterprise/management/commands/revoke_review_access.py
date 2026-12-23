from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from enterprise.models import Audit, ReviewAccess, ReviewAudit


class Command(BaseCommand):
    help = "撤销企业管理员的对话查阅专项授权（部署运维受控命令）。"

    def add_arguments(self, parser):
        parser.add_argument("--user-id", type=int, required=True)
        parser.add_argument("--by", type=int, required=True)

    def handle(self, *args, **options):
        with transaction.atomic():
            count = ReviewAccess.objects.filter(
                admin_id=options["user_id"], revoked_at__isnull=True
            ).update(revoked_at=timezone.now())
            if count:
                ReviewAudit.objects.create(
                    operator_id=options["by"],
                    kind="revoked",
                    result="ok",
                    target_actor_id=options["user_id"],
                )
                Audit.objects.create(
                    actor=options["by"],
                    action="撤销对话查阅授权",
                    target=f"管理员 {options['user_id']}",
                )
        self.stdout.write(f"已撤销管理员 {options['user_id']} 的 {count} 条有效授权。")
