from django.core.management.base import BaseCommand
from django.utils import timezone

from enterprise.models import ReviewAccess


class Command(BaseCommand):
    help = "列出对话查阅专项授权（部署运维受控命令）。"

    def handle(self, *args, **options):
        rows = ReviewAccess.objects.order_by("-granted_at")[:200]
        if not rows:
            self.stdout.write("暂无对话查阅授权记录。")
            return
        tz_name = timezone.get_current_timezone_name()
        for access in rows:
            if access.revoked_at is not None:
                state = "已撤销"
            elif access.expires_at and access.expires_at <= timezone.now():
                state = "已过期"
            else:
                state = "有效"
            expires = (
                timezone.localtime(access.expires_at).strftime("%Y-%m-%d %H:%M")
                if access.expires_at
                else "-"
            )
            self.stdout.write(
                f"管理员 {access.admin_id} · {state} · 授予人 {access.granted_by}"
                f" · 工单 {access.ticket_ref or '-'}"
                f" · 授予 {timezone.localtime(access.granted_at):%Y-%m-%d %H:%M}"
                f" · 到期 {expires}（{tz_name}）"
            )
