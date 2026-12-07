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
            ("approval", "待审批"),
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
