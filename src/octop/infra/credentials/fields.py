"""Auth-kind → user-field mapping and server-side validation.

The template editor pre-fills these default field sets when the admin switches
the credential kind (mirroring the moss MCP-template mechanism). Presets are
convenience only — admins may edit keys, toggle required, add and remove any
field (including preset ones). Each preset field carries an ``auth_role`` so the
broker can locate the auth material after key renames; if every field for a
role is removed, brokered calls fail with an explicit localized error instead
of silently sending broken auth headers.
"""

from __future__ import annotations

import re

from octop.infra.credentials.models import (
    AUTH_ROLES,
    CONSUMER_TYPES,
    CREDENTIAL_KINDS,
    OWNER_TYPES,
    LocalizedText,
    RotationPolicy,
    TargetPolicy,
    TemplateField,
    TestOperation,
)
from octop.infra.credentials.ssrf_guard import (
    SERVICE_HTTPS,
    UnsafeBrokerUrlError,
    normalize_path,
    service_base,
)
from octop.infra.errors import ErrorCode, MossworkError

FIELD_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{1,31}$")
HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9-]+$")
RESERVED_FIELD_KEYS = frozenset(
    {"authorization", "vault_ref", "instance_id", "secret_blob", "credential_id"}
)
ALLOWED_HTTP_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")
MAX_FIELDS = 12
MAX_VALUE_LEN = 512


def _field(
    key: str,
    zh: str,
    en: str,
    *,
    input_type: str = "text",
    required: bool = True,
    secret: bool = False,
    auth_role: str | None = None,
) -> TemplateField:
    return TemplateField(
        key=key,
        label=LocalizedText(zh=zh, en=en),
        input_type=input_type,  # type: ignore[arg-type]
        required=required,
        secret=secret,
        auth_role=auth_role,  # type: ignore[arg-type]
    )


def address_field(default: str = "") -> TemplateField:
    return TemplateField(
        key="base_url",
        input_type="url",
        required=True,
        label=LocalizedText(zh="服务地址", en="Service URL"),
        default_value=default,
    )


def checked_base(raw: str) -> str:
    try:
        return service_base(raw)
    except UnsafeBrokerUrlError:
        raise _invalid("invalid service URL", issue="base_url_https") from None


# Default field sets per kind — presets only, fully editable/removable.
DEFAULT_FIELDS_BY_KIND: dict[str, list[TemplateField]] = {
    "http_basic": [
        address_field(),
        _field("username", "用户名", "Username", auth_role="username"),
        _field(
            "password",
            "密码",
            "Password",
            input_type="password",
            secret=True,
            auth_role="password",
        ),
    ],
    "api_key_header": [
        address_field(),
        _field(
            "api_key",
            "API 密钥",
            "API key",
            input_type="password",
            secret=True,
            auth_role="api_key",
        ),
    ],
    "bearer_token": [
        address_field(),
        _field(
            "token",
            "访问令牌",
            "Access token",
            input_type="password",
            secret=True,
            auth_role="token",
        ),
    ],
    "oauth2": [
        address_field(),
        _field("client_id", "客户端 ID", "Client ID", auth_role="client_id"),
        _field(
            "client_secret",
            "客户端密钥",
            "Client secret",
            input_type="password",
            secret=True,
            auth_role="client_secret",
        ),
    ],
    "client_credentials": [
        address_field(),
        _field("client_id", "客户端 ID", "Client ID", auth_role="client_id"),
        _field(
            "client_secret",
            "客户端密钥",
            "Client secret",
            input_type="password",
            secret=True,
            auth_role="client_secret",
        ),
    ],
}

# Auth roles each kind needs to be able to build its auth header at call time.
# Not enforced on save (presets are convenience only) — used by
# ``missing_auth_roles`` for editor warnings and explicit broker denial.
REQUIRED_AUTH_ROLES_BY_KIND: dict[str, tuple[str, ...]] = {
    "http_basic": ("username", "password"),
    "api_key_header": ("api_key",),
    "bearer_token": ("token",),
    "oauth2": ("client_id", "client_secret"),
    "client_credentials": ("client_id", "client_secret"),
}


def _invalid(reason: str, issue: str | None = None) -> MossworkError:
    details: dict[str, str] = {"reason": reason}
    if issue:
        details["issue"] = issue
    return MossworkError(ErrorCode.CREDENTIAL_TEMPLATE_INVALID, reason, details=details)


def validate_owner_type(value: str) -> str:
    if value not in OWNER_TYPES:
        raise _invalid(f"owner_type must be one of {OWNER_TYPES}", issue="owner_type_invalid")
    return value


def validate_kind(value: str) -> str:
    if value not in CREDENTIAL_KINDS:
        raise _invalid(f"kind must be one of {CREDENTIAL_KINDS}", issue="kind_invalid")
    return value


def validate_consumer_types(values: list[str]) -> list[str]:
    cleaned = sorted({v for v in values if v})
    unknown = [v for v in cleaned if v not in CONSUMER_TYPES]
    if unknown:
        raise _invalid(f"unknown consumer types: {unknown}", issue="consumer_types_invalid")
    return cleaned or ["agent_skill", "cron_job"]


def validate_template_fields(kind: str, fields: list[TemplateField]) -> list[TemplateField]:
    urls = [f for f in fields if f.input_type == "url"]
    if urls:
        f = urls[0]
        if len(urls) != 1 or fields[0] is not f or f.secret or not f.required or f.auth_role:
            raise _invalid("invalid service field", issue="base_url_https")
        if f.default_value:
            checked_base(f.default_value)
    if any(f.default_value for f in fields if f.input_type != "url"):
        raise _invalid("only service URLs support defaults")
    if len(fields) - len(urls) > MAX_FIELDS:
        raise _invalid(f"at most {MAX_FIELDS} fields per template", issue="too_many_fields")
    seen: set[str] = set()
    roles_seen: set[str] = set()
    for f in fields:
        if not FIELD_KEY_RE.match(f.key):
            raise _invalid(
                f"field key {f.key!r} must match {FIELD_KEY_RE.pattern}",
                issue="field_key_invalid",
            )
        if f.key in RESERVED_FIELD_KEYS or (urls and f.input_type != "url" and f.key == "base_url"):
            raise _invalid(f"field key {f.key!r} is reserved", issue="field_key_reserved")
        if f.key in seen:
            raise _invalid(f"duplicate field key {f.key!r}", issue="field_key_duplicate")
        seen.add(f.key)
        if f.secret and f.input_type != "password":
            raise _invalid(
                f"secret field {f.key!r} must use password input",
                issue="secret_needs_password",
            )
        if f.auth_role is not None:
            if f.auth_role not in AUTH_ROLES:
                raise _invalid(f"unknown auth_role {f.auth_role!r}", issue="auth_role_invalid")
            if f.auth_role in roles_seen:
                raise _invalid(f"duplicate auth_role {f.auth_role!r}", issue="auth_role_duplicate")
            roles_seen.add(f.auth_role)
    return fields


def auth_key(fields: list[TemplateField], role: str) -> str | None:
    explicit = next((f.key for f in fields if f.auth_role == role), None)
    return explicit or next(
        (f.key for f in fields if f.input_type != "url" and f.key == role and not f.auth_role),
        None,
    )


def require_auth_fields(kind: str, fields: list[TemplateField]) -> None:
    missing = [
        role for role in REQUIRED_AUTH_ROLES_BY_KIND.get(kind, ()) if not auth_key(fields, role)
    ]
    if missing:
        raise _invalid(", ".join(missing), issue="missing_auth_fields")


def missing_auth_roles(kind: str, fields: list[TemplateField]) -> list[str]:
    """Roles of *kind* no field carries — non-fatal, for warnings/denials."""
    carried = {f.auth_role for f in fields if f.auth_role}
    return [r for r in REQUIRED_AUTH_ROLES_BY_KIND.get(kind, ()) if r not in carried]


def _url_ok(url: str, *, loopback_test: bool) -> bool:
    """https always; plain-http only for explicit loopback_test scopes."""
    if url.startswith("https://"):
        return True
    return loopback_test and url.startswith(
        ("http://127.0.0.1", "http://localhost", "http://[::1]")
    )


def path_allowed(path: str, policy: TargetPolicy) -> bool:
    return any(
        path == prefix or path.startswith(prefix.rstrip("/") + "/")
        for prefix in policy.allowed_path_prefixes
    )


def validate_test_operation(policy: TargetPolicy, operation: TestOperation | None) -> None:
    if operation is None:
        return
    if operation.method not in policy.allowed_methods:
        raise _invalid("test method not allowed", issue="test_method_denied")
    try:
        path = normalize_path(operation.path)
    except UnsafeBrokerUrlError:
        raise _invalid("invalid test path", issue="test_path_denied") from None
    if not path_allowed(path, policy):
        raise _invalid("test path not allowed", issue="test_path_denied")


def validate_target_policy(kind: str, policy: TargetPolicy) -> TargetPolicy:
    http_kinds = ("http_basic", "api_key_header", "bearer_token")
    loopback_test = policy.network_scope == "loopback_test"
    if policy.network_scope not in ("public_https", "loopback_test", SERVICE_HTTPS):
        raise _invalid("invalid network scope")
    if (
        policy.network_scope != SERVICE_HTTPS
        and (kind in http_kinds or kind == "oauth2")
        and not _url_ok(policy.base_url, loopback_test=loopback_test)
    ):
        raise _invalid("target_policy.base_url must be an https:// origin", issue="base_url_https")
    if kind in http_kinds and not policy.allowed_path_prefixes:
        raise _invalid(
            "target_policy.allowed_path_prefixes must not be empty",
            issue="path_prefixes_empty",
        )
    for prefix in policy.allowed_path_prefixes:
        if not prefix.startswith("/") or ".." in prefix or "\\" in prefix:
            raise _invalid(
                f"path prefix {prefix!r} must start with / and stay relative",
                issue="path_prefix_invalid",
            )
    for method in policy.allowed_methods:
        if method not in ALLOWED_HTTP_METHODS:
            raise _invalid(
                f"method {method!r} not allowed (use {ALLOWED_HTTP_METHODS})",
                issue="method_invalid",
            )
    if kind == "api_key_header" and (
        not policy.header_name or not HEADER_NAME_RE.match(policy.header_name)
    ):
        raise _invalid(
            "api_key_header requires a valid target_policy.header_name",
            issue="header_name_invalid",
        )
    if kind == "oauth2":
        if not _url_ok(policy.authorization_url or "", loopback_test=loopback_test):
            raise _invalid(
                "oauth2 requires https:// target_policy.authorization_url",
                issue="authorization_url_https",
            )
        if not _url_ok(policy.token_url or "", loopback_test=loopback_test):
            raise _invalid(
                "oauth2 requires https:// target_policy.token_url",
                issue="token_url_https",
            )
    if kind == "client_credentials" and not _url_ok(
        policy.token_url or "", loopback_test=loopback_test
    ):
        raise _invalid(
            "client_credentials requires https:// target_policy.token_url",
            issue="token_url_https",
        )
    if policy.allow_cross_origin_redirect:
        raise _invalid(
            "cross-origin redirects are not supported in this release",
            issue="cross_origin_redirect",
        )
    return policy


def validate_field_values(fields: list[TemplateField], values: dict[str, str]) -> dict[str, str]:
    known = {f.key for f in fields}
    extra = sorted(set(values) - known)
    if extra:
        raise MossworkError(
            ErrorCode.CREDENTIAL_FIELD_INVALID,
            f"unexpected field keys: {extra}",
            details={"reason": f"unexpected keys: {extra}"},
        )
    cleaned: dict[str, str] = {}
    for f in fields:
        raw = values.get(f.key)
        text = (raw or "").strip()
        if not text:
            if f.required:
                raise MossworkError(
                    ErrorCode.CREDENTIAL_FIELD_INVALID,
                    f"missing required field: {f.key}",
                    details={"reason": f"missing required field: {f.key}"},
                )
            continue
        if len(text) > MAX_VALUE_LEN:
            raise MossworkError(
                ErrorCode.CREDENTIAL_FIELD_INVALID,
                f"field {f.key} exceeds {MAX_VALUE_LEN} characters",
                details={"reason": f"field {f.key} too long"},
            )
        cleaned[f.key] = checked_base(text) if f.input_type == "url" else text
    return cleaned


def expires_at_from_policy(policy: RotationPolicy, now: int) -> int | None:
    if policy.expires_after_days and policy.expires_after_days > 0:
        return now + policy.expires_after_days * 86400
    return None


def credential_values(
    fields: list[TemplateField], policy: TargetPolicy, values: dict[str, str]
) -> dict[str, str]:
    if policy.network_scope == "loopback_test":
        return validate_field_values([f for f in fields if f.input_type != "url"], values)
    address = next((f for f in fields if f.input_type == "url"), None)
    if policy.base_url and not any(f.key == "base_url" and f.input_type != "url" for f in fields):
        if address is None:
            address = address_field(policy.base_url)
            fields = [address, *fields]
        values = {address.key: policy.base_url, **values}
    cleaned = validate_field_values(fields, values)
    # Only the form uses the configurable key. Vault and broker share one address key.
    if address and address.key != "base_url":
        cleaned["base_url"] = cleaned.pop(address.key)
    return cleaned
