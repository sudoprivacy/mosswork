from django.db import migrations, models
from django.utils import timezone


def retire_pending_calls(apps, schema_editor):
    runs = apps.get_model("enterprise", "Run").objects.using(schema_editor.connection.alias)
    events = apps.get_model("enterprise", "Event").objects.using(schema_editor.connection.alias)
    message = "旧版待审批请求已结束，工具尚未执行。可在本会话重新发送。"
    for run_id in runs.select_for_update().filter(status="approval").values_list("pk", flat=True):
        runs.filter(pk=run_id).update(status="failed", answer=message, updated_at=timezone.now())
        events.create(run_id=run_id, message=message)


class Migration(migrations.Migration):
    dependencies = [("enterprise", "0006_modelcredential")]
    operations = [
        migrations.RunPython(retire_pending_calls, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="run",
            name="status",
            field=models.CharField(
                choices=[
                    ("running", "执行中"),
                    ("dispatching", "执行工具中"),
                    ("completed", "已完成"),
                    ("failed", "失败"),
                    ("unknown", "结果待核实"),
                    ("rejected", "已拒绝"),
                ],
                default="running",
                max_length=20,
            ),
        ),
    ]
