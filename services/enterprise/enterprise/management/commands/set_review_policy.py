from datetime import datetime

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from enterprise.models import Audit, ReviewAudit, ReviewPolicy

SUGGESTED_NOTICE = (
    "这是企业 Agent 对话。经企业授权的管理员可在规定范围内查阅提问和回复，查阅会留痕。"
)


def parse_datetime(raw):
    try:
        parsed = datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        raise CommandError("时间需要 ISO 格式，例如 2027-01-01T00:00:00") from None
    return parsed if parsed.tzinfo else timezone.make_aware(parsed)


class Command(BaseCommand):
    help = (
        f"设置对话查阅策略（单行幂等更新；告知文案建议采用需求文档 4.C 原文：“{SUGGESTED_NOTICE}”）"
    )

    def add_arguments(self, parser):
        parser.add_argument("--enabled-at", required=True)
        parser.add_argument("--earliest-from", required=True)
        parser.add_argument("--notice-zh", required=True)
        parser.add_argument("--notice-en", default="")
        parser.add_argument("--contact", required=True)
        parser.add_argument("--include-hidden", action="store_true")
        parser.add_argument("--by", type=int, required=True)

    def handle(self, *args, **options):
        enabled_at = parse_datetime(options["enabled_at"])
        earliest_from = parse_datetime(options["earliest_from"])
        with transaction.atomic():
            policy = ReviewPolicy.objects.select_for_update().first()
            if policy:
                policy.enabled_at = enabled_at
                policy.earliest_from = earliest_from
                policy.notice_zh = options["notice_zh"]
                policy.notice_en = options["notice_en"]
                policy.contact = options["contact"][:200]
                policy.include_hidden = options["include_hidden"]
                policy.policy_version += 1
                policy.save()
            else:
                policy = ReviewPolicy.objects.create(
                    enabled_at=enabled_at,
                    earliest_from=earliest_from,
                    notice_zh=options["notice_zh"],
                    notice_en=options["notice_en"],
                    contact=options["contact"][:200],
                    include_hidden=options["include_hidden"],
                )
            ReviewAudit.objects.create(
                operator_id=options["by"],
                kind="policy",
                result="ok",
                policy_version=policy.policy_version,
            )
            Audit.objects.create(
                actor=options["by"],
                action="更新对话查阅策略",
                target=f"v{policy.policy_version}",
            )
        self.stdout.write(
            f"对话查阅策略已更新到 v{policy.policy_version}"
            f"（最早可查 {policy.earliest_from:%Y-%m-%d %H:%M}，"
            f"包含隐藏会话：{'是' if policy.include_hidden else '否'}）。"
        )
