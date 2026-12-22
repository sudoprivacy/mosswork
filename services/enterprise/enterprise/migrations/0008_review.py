import uuid

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("enterprise", "0007_retire_tool_approvals")]

    operations = [
        migrations.CreateModel(
            name="ReviewAccess",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("admin_id", models.PositiveBigIntegerField()),
                ("granted_by", models.PositiveBigIntegerField()),
                ("ticket_ref", models.CharField(blank=True, max_length=200)),
                ("granted_at", models.DateTimeField(auto_now_add=True)),
                ("expires_at", models.DateTimeField(blank=True, null=True)),
                ("revoked_at", models.DateTimeField(blank=True, null=True)),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        condition=models.Q(("revoked_at__isnull", True)),
                        fields=("admin_id",),
                        name="review_access_active_once",
                    )
                ]
            },
        ),
        migrations.CreateModel(
            name="ReviewPolicy",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("earliest_from", models.DateTimeField()),
                ("enabled_at", models.DateTimeField()),
                ("policy_version", models.PositiveIntegerField(default=1)),
                ("notice_zh", models.TextField()),
                ("notice_en", models.TextField(blank=True)),
                ("contact", models.CharField(max_length=200)),
                ("include_hidden", models.BooleanField(default=False)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
        ),
        migrations.CreateModel(
            name="ReviewAudit",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "request_id",
                    models.UUIDField(default=uuid.uuid4, editable=False),
                ),
                (
                    "kind",
                    models.CharField(
                        choices=[
                            ("read", "成功读取"),
                            ("denied", "拒绝"),
                            ("granted", "授权"),
                            ("revoked", "撤销"),
                            ("policy", "策略变更"),
                        ],
                        max_length=12,
                    ),
                ),
                ("operator_id", models.PositiveBigIntegerField()),
                ("target_actor_id", models.PositiveBigIntegerField(blank=True, null=True)),
                ("agent_id", models.PositiveBigIntegerField(blank=True, null=True)),
                ("session_id", models.UUIDField(blank=True, null=True)),
                ("date_from", models.DateTimeField(blank=True, null=True)),
                ("date_to", models.DateTimeField(blank=True, null=True)),
                ("page_desc", models.CharField(blank=True, max_length=100)),
                (
                    "reason",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("troubleshoot", "技术问题排查"),
                            ("support", "员工支持"),
                            ("compliance", "内部合规复核"),
                        ],
                        max_length=20,
                    ),
                ),
                ("result", models.CharField(max_length=20)),
                ("policy_version", models.PositiveIntegerField(null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
            ],
            options={
                "indexes": [
                    models.Index(
                        fields=("operator_id", "created_at"), name="review_audit_operator"
                    ),
                    models.Index(
                        fields=("target_actor_id", "created_at"), name="review_audit_target"
                    ),
                    models.Index(fields=("session_id", "created_at"), name="review_audit_session"),
                ]
            },
        ),
        migrations.AddIndex(
            model_name="run",
            index=models.Index(fields=("mode", "created_at"), name="run_mode_time"),
        ),
        migrations.AddIndex(
            model_name="run",
            index=models.Index(fields=("actor", "mode", "created_at"), name="run_actor_mode_time"),
        ),
        migrations.AddIndex(
            model_name="run",
            index=models.Index(fields=("agent", "mode", "created_at"), name="run_agent_mode_time"),
        ),
        migrations.AddIndex(
            model_name="run",
            index=models.Index(fields=("session_id", "created_at"), name="run_session_time"),
        ),
    ]
