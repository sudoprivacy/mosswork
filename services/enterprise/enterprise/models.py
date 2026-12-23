import uuid

from django.db import models
from django.utils import timezone


class Capability(models.Model):
    name = models.CharField(max_length=100, unique=True)
    kind = models.CharField(
        max_length=20, choices=[("expert", "专家指令"), ("skill", "技能"), ("tool", "连接器工具")]
    )
    instruction = models.TextField(blank=True)
    connector = models.CharField(max_length=128, blank=True)
    tool = models.CharField(max_length=128, blank=True)
    # Bound arguments are enforced at dispatch, e.g. a fixed department_id.
    credential_owner = models.PositiveBigIntegerField(null=True, blank=True)
    fixed_arguments = models.JSONField(default=dict)
    active = models.BooleanField(default=True)


class Agent(models.Model):
    source_agent_id = models.CharField(max_length=255, null=True, unique=True)
    archived = models.BooleanField(default=False)
    name = models.CharField(max_length=100)
    description = models.CharField(max_length=500, blank=True)
    owner = models.PositiveBigIntegerField()
    department = models.CharField(max_length=128, blank=True)
    draft = models.JSONField(default=dict)
    production = models.ForeignKey("Version", null=True, on_delete=models.PROTECT, related_name="+")
    suspended = models.BooleanField(default=False)
    revision = models.PositiveIntegerField(default=1)
    updated_at = models.DateTimeField(auto_now=True)


class ModelCredential(models.Model):
    agent = models.ForeignKey(Agent, on_delete=models.CASCADE)
    provider = models.CharField(max_length=180)
    endpoint = models.TextField()
    ciphertext = models.TextField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["agent", "provider", "endpoint"], name="enterprise_agent_model_destination"
            )
        ]


class Version(models.Model):
    agent = models.ForeignKey(Agent, on_delete=models.PROTECT, related_name="versions")
    number = models.PositiveIntegerField()
    manifest = models.JSONField()
    author = models.PositiveBigIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["agent", "number"], name="version_number")]


class Grant(models.Model):
    agent = models.ForeignKey(Agent, on_delete=models.CASCADE, related_name="grants")
    kind = models.CharField(
        max_length=15,
        choices=[("all", "全员"), ("department", "部门"), ("user", "员工")],
    )
    subject = models.CharField(max_length=128)
    can_run = models.BooleanField(default=True)
    # Null grants all bound tools. An empty list grants model-only access.
    tools = models.JSONField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["agent", "kind", "subject"], name="agent_subject")
        ]


class Run(models.Model):
    session_id = models.UUIDField(default=uuid.uuid4, db_index=True)

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    agent = models.ForeignKey(Agent, on_delete=models.PROTECT)
    version = models.ForeignKey(Version, null=True, on_delete=models.PROTECT)
    manifest = models.JSONField()
    actor = models.PositiveBigIntegerField()
    request_key = models.UUIDField()
    mode = models.CharField(max_length=12)
    status = models.CharField(
        max_length=20,
        default="running",
        choices=[
            ("running", "执行中"),
            ("dispatching", "执行工具中"),
            ("completed", "已完成"),
            ("failed", "失败"),
            ("unknown", "结果待核实"),
            ("rejected", "已拒绝"),
        ],
    )
    question = models.TextField()
    answer = models.TextField(blank=True)
    pending = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["actor", "request_key"], name="run_request")]
        indexes = [
            models.Index(fields=["mode", "created_at"], name="run_mode_time"),
            models.Index(fields=["actor", "mode", "created_at"], name="run_actor_mode_time"),
            models.Index(fields=["agent", "mode", "created_at"], name="run_agent_mode_time"),
            models.Index(fields=["session_id", "created_at"], name="run_session_time"),
        ]


class Event(models.Model):
    run = models.ForeignKey(Run, on_delete=models.CASCADE, related_name="events")
    message = models.CharField(max_length=300)
    created_at = models.DateTimeField(auto_now_add=True)


class Audit(models.Model):
    actor = models.PositiveBigIntegerField()
    action = models.CharField(max_length=100)
    target = models.CharField(max_length=200)
    created_at = models.DateTimeField(auto_now_add=True)


class Conversation(models.Model):
    """Employee chat thread, including empty threads created from the expert sidebar."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    agent = models.ForeignKey(Agent, on_delete=models.PROTECT)
    actor = models.PositiveBigIntegerField()
    version = models.ForeignKey(Version, on_delete=models.PROTECT)
    title = models.CharField(max_length=200, blank=True)
    pinned = models.BooleanField(default=False)
    hidden = models.BooleanField(default=False)
    created_at = models.DateTimeField(default=timezone.now)
    last_active = models.DateTimeField(default=timezone.now)

    class Meta:
        indexes = [
            models.Index(fields=["actor", "agent", "-last_active"], name="ent_conversation_list")
        ]


class ReviewAccess(models.Model):
    """Deploy-operator-issued grant letting one admin read cross-employee transcripts."""

    admin_id = models.PositiveBigIntegerField()
    granted_by = models.PositiveBigIntegerField()
    ticket_ref = models.CharField(max_length=200, blank=True)
    granted_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["admin_id"],
                condition=models.Q(revoked_at__isnull=True),
                name="review_access_active_once",
            )
        ]


class ReviewPolicy(models.Model):
    """Single-row policy bounding cross-employee reads and the employee notice."""

    earliest_from = models.DateTimeField()
    enabled_at = models.DateTimeField()
    policy_version = models.PositiveIntegerField(default=1)
    notice_zh = models.TextField()
    notice_en = models.TextField(blank=True)
    contact = models.CharField(max_length=200)
    include_hidden = models.BooleanField(default=False)
    singleton = models.BooleanField(default=True, unique=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            # The unique index alone still allows one True row alongside one
            # explicitly-written False row; only True is a valid state.
            models.CheckConstraint(
                condition=models.Q(singleton=True),
                name="review_policy_singleton_true",
            ),
        ]


class ReviewAudit(models.Model):
    """Write-ahead trail for every review attempt and grant/policy change.

    Read attempts are audited on every outcome (success, 403, 404 and 400); the
    list and confirm pages do not produce audit rows.
    """

    KINDS = [
        ("read", "成功读取"),
        ("denied", "拒绝"),
        ("granted", "授权"),
        ("revoked", "撤销"),
        ("policy", "策略变更"),
    ]
    REASONS = [
        ("troubleshoot", "技术问题排查"),
        ("support", "员工支持"),
        ("compliance", "内部合规复核"),
    ]
    request_id = models.UUIDField(default=uuid.uuid4, editable=False)
    kind = models.CharField(max_length=12, choices=KINDS)
    operator_id = models.PositiveBigIntegerField()
    target_actor_id = models.PositiveBigIntegerField(null=True, blank=True)
    agent_id = models.PositiveBigIntegerField(null=True, blank=True)
    session_id = models.UUIDField(null=True, blank=True)
    date_from = models.DateTimeField(null=True, blank=True)
    date_to = models.DateTimeField(null=True, blank=True)
    page_desc = models.CharField(max_length=100, blank=True)
    first_run_id = models.UUIDField(null=True, blank=True)
    last_run_id = models.UUIDField(null=True, blank=True)
    reason = models.CharField(max_length=20, choices=REASONS, blank=True)
    result = models.CharField(max_length=20)
    policy_version = models.PositiveIntegerField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=["operator_id", "created_at"], name="review_audit_operator"),
            models.Index(fields=["target_actor_id", "created_at"], name="review_audit_target"),
            models.Index(fields=["session_id", "created_at"], name="review_audit_session"),
        ]
