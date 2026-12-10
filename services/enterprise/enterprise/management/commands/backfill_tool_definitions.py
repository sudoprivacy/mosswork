from django.core.management.base import BaseCommand

from enterprise.catalog import fill_tool_definitions
from enterprise.identity import ServiceError, bridge
from enterprise.models import Run, Version


class Command(BaseCommand):
    help = "补齐旧发布版本和试跑会话中已绑定工具的参数定义。可重复运行。"

    def handle(self, *args, **options):
        catalogs = {}
        updated = missing = 0
        for rows, owner_field in (
            (Version.objects.all(), "author"),
            (Run.objects.filter(mode="test"), "actor"),
        ):
            for row in rows.only("manifest", owner_field).iterator(chunk_size=100):
                caps = [
                    c
                    for c in row.manifest["capabilities"]
                    if c["kind"] == "tool" and "input_schema" not in c
                ]
                if not caps:
                    continue
                owner = getattr(row, owner_field)
                if owner not in catalogs:
                    try:
                        catalogs[owner] = bridge(
                            "resource-choices",
                            {"user_id": owner, "include_tool_schemas": True},
                        )["items"]
                    except ServiceError as exc:
                        self.stderr.write(f"无法读取用户 {owner} 的工具定义：{exc}")
                        catalogs[owner] = []
                fill_tool_definitions(caps, catalogs[owner])
                filled = sum("input_schema" in c for c in caps)
                missing += len(caps) - filled
                if filled:
                    row.save(update_fields=["manifest"])
                    updated += filled
        self.stdout.write(f"已补齐 {updated} 项工具定义，仍缺少 {missing} 项。")
