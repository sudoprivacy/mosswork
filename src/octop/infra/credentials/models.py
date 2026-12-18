"""Pydantic models for the credential domain (templates, policies, fields)."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints

OwnerType = Literal["user", "department", "company"]
CredentialKind = Literal[
    "http_basic", "api_key_header", "bearer_token", "oauth2", "client_credentials"
]
ConsumerType = Literal["agent_skill", "cron_job", "connector_instance"]
FieldInputType = Literal["text", "password", "url"]
AuthRole = Literal["username", "password", "api_key", "token", "client_id", "client_secret"]

OWNER_TYPES: tuple[str, ...] = ("user", "department", "company")
CREDENTIAL_KINDS: tuple[str, ...] = (
    "http_basic",
    "api_key_header",
    "bearer_token",
    "oauth2",
    "client_credentials",
)
CONSUMER_TYPES: tuple[str, ...] = ("agent_skill", "cron_job", "connector_instance")
AUTH_ROLES: tuple[str, ...] = (
    "username",
    "password",
    "api_key",
    "token",
    "client_id",
    "client_secret",
)


class LocalizedText(BaseModel):
    zh: str = ""
    en: str = ""


class TemplateField(BaseModel):
    key: str
    label: LocalizedText = Field(default_factory=LocalizedText)
    input_type: FieldInputType = "text"
    default_value: str = ""
    required: bool = False
    secret: bool = False
    help: LocalizedText = Field(default_factory=LocalizedText)
    # Which broker auth material this field carries (preset default fields carry
    # one; admins may edit/remove freely — presets are convenience only).
    auth_role: AuthRole | None = None


class TargetPolicy(BaseModel):
    base_url: str = ""
    allowed_path_prefixes: list[str] = Field(default_factory=list)
    allowed_methods: list[str] = Field(default_factory=lambda: ["GET"])
    network_scope: str = "public_https"
    allow_cross_origin_redirect: bool = False
    header_name: str | None = None  # api_key_header: fixed header the broker injects
    authorization_url: str | None = None  # oauth2: admin-configured authorize endpoint
    token_url: str | None = None  # oauth2 / client_credentials: token endpoint


def _default_consumer_types() -> list[ConsumerType]:
    return ["agent_skill", "cron_job"]


class TestOperation(BaseModel):
    method: str = "GET"
    path: str


class RotationPolicy(BaseModel):
    remind_after_days: int | None = None
    expires_after_days: int | None = None


class TemplateCreateBody(BaseModel):
    template_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    owner_type: OwnerType
    name: LocalizedText
    description: LocalizedText = Field(default_factory=LocalizedText)
    kind: CredentialKind
    fields: list[TemplateField] = Field(default_factory=list)
    target_policy: TargetPolicy = Field(default_factory=TargetPolicy)
    consumer_types: list[ConsumerType] = Field(default_factory=_default_consumer_types)
    test_operation: TestOperation | None = None
    rotation_policy: RotationPolicy = Field(default_factory=RotationPolicy)


class TemplatePatchBody(BaseModel, extra="forbid"):
    revision: int | None = None
    name: LocalizedText | None = None
    description: LocalizedText | None = None
    fields: list[TemplateField] | None = None
    target_policy: TargetPolicy | None = None
    consumer_types: list[ConsumerType] | None = None
    test_operation: TestOperation | None = None
    rotation_policy: RotationPolicy | None = None
    status: Literal["active", "deprecated"] | None = None


class CredentialCreateBody(BaseModel):
    template_id: str
    display_name: str
    field_values: dict[str, str] = Field(default_factory=dict)
    department_ids: list[str] = Field(default_factory=list)  # admin: department scope only
