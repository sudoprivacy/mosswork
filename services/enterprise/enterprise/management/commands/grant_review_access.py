from datetime import datetime

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from enterprise.models import Audit, ReviewAccess, ReviewAudit


def parse_datetime(raw):
    try:
        parsed = datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        raise CommandError("时间需要 ISO 格式，例如 2027-01-31T00:00:00") from None
    return parsed if parsed.tzinfo else timezone.make_aware(parsed)


class Command(BaseCommand):
    help = "授予企业管理员跨员工对话查阅专项授权（部署运维受控命令）。"

    def add_arguments(self, parser):
        parser.add_argument("--user-id", type=int, required=True)
        parser.add_argument("--granted-by", type=int, required=True)
        parser.add_argument("--ticket", default="")
        parser.add_argument("--expires", default="")

    def handle(self, *args, **options):
        expires = parse_datetime(options["expires"]) if options["expires"] else None
        now = timezone.now()
        with transaction.atomic():
            old = ReviewAccess.objects.filter(
                admin_id=options["user_id"], revoked_at__isnull=True
            ).first()
            if old:
                old.revoked_at = now
                old.save(update_fields=["revoked_at"])
                ReviewAudit.objects.create(
                    operator_id=options["granted_by"],
                    kind="revoked",
                    result="superseded",
                    target_actor_id=options["user_id"],
                )
            ReviewAccess.objects.create(
                admin_id=options["user_id"],
                granted_by=options["granted_by"],
                ticket_ref=options["ticket"][:200],
                expires_at=expires,
            )
            ReviewAudit.objects.create(
                operator_id=options["granted_by"],
                kind="granted",
                result="ok",
                target_actor_id=options["user_id"],
            )
            Audit.objects.create(
                actor=options["granted_by"],
                action="授予对话查阅授权",
                target=f"管理员 {options['user_id']}",
            )
        self.stdout.write(
            f"已授予管理员 {options['user_id']} 对话查阅授权（工单 {options['ticket'] or '-'}）。"
        )
