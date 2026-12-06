"""Auth-kind → user-field mapping and server-side validation.

The template editor pre-fills these default field sets when the admin switches
the credential kind (mirroring the moss MCP-template mechanism); admins may add
or remove non-required fields. The broker only accepts payloads whose keys match
the template exactly.
"""

from __future__ import annotations

import re

from octop.infra.credentials.models import (
    CONSUMER_TYPES,
    CREDENTIAL_KINDS,
    OWNER_TYPES,
    LocalizedText,
    RotationPolicy,
    TargetPolicy,
    TemplateField,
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
) -> TemplateField:
    return TemplateField(
        key=key,
        label=LocalizedText(zh=zh, en=en),
        input_type=input_type,  # type: ignore[arg-type]
        required=required,
        secret=secret,
    )


# Default field sets per kind. Required keys must survive admin edits.
DEFAULT_FIELDS_BY_KIND: dict[str, list[TemplateField]] = {
    "http_basic": [
        _field("username", "用户名", "Username"),
        _field("password", "密码", "Password", input_type="password", secret=True),
    ],
    "api_key_header": [
        _field("api_key", "API 密钥", "API key", input_type="password", secret=True),
    ],
    "bearer_token": [
        _field("token", "访问令牌", "Access token", input_type="password", secret=True),
    ],
    "oauth2": [
        _field("client_id", "客户端 ID", "Client ID"),
        _field(
            "client_secret",
            "客户端密钥",
            "Client secret",
            input_type="password",
            secret=True,
        ),
    ],
    "client_credentials": [
        _field("client_id", "客户端 ID", "Client ID"),
        _field(
            "client_secret",
            "客户端密钥",
            "Client secret",
            input_type="password",
            secret=True,
        ),
    ],
}

REQUIRED_KEYS_BY_KIND: dict[str, frozenset[str]] = {
    kind: frozenset(f.key for f in fields if f.required)
    for kind, fields in DEFAULT_FIELDS_BY_KIND.items()
}


def _invalid(reason: str) -> MossworkError:
    return MossworkError(ErrorCode.CREDENTIAL_TEMPLATE_INVALID, reason, details={"reason": reason})


def validate_owner_type(value: str) -> str:
    if value not in OWNER_TYPES:
        raise _invalid(f"owner_type must be one of {OWNER_TYPES}")
    return value


def validate_kind(value: str) -> str:
    if value not in CREDENTIAL_KINDS:
        raise _invalid(f"kind must be one of {CREDENTIAL_KINDS}")
    return value


def validate_consumer_types(values: list[str]) -> list[str]:
    cleaned = sorted({v for v in values if v})
    unknown = [v for v in cleaned if v not in CONSUMER_TYPES]
    if unknown:
        raise _invalid(f"unknown consumer types: {unknown}")
    return cleaned or ["agent_skill", "cron_job"]


def validate_template_fields(kind: str, fields: list[TemplateField]) -> list[TemplateField]:
    if len(fields) > MAX_FIELDS:
        raise _invalid(f"at most {MAX_FIELDS} fields per template")
    seen: set[str] = set()
    for f in fields:
        if not FIELD_KEY_RE.match(f.key):
            raise _invalid(f"field key {f.key!r} must match {FIELD_KEY_RE.pattern}")
        if f.key in RESERVED_FIELD_KEYS:
            raise _invalid(f"field key {f.key!r} is reserved")
        if f.key in seen:
            raise _invalid(f"duplicate field key {f.key!r}")
        seen.add(f.key)
        if f.secret and f.input_type != "password":
            raise _invalid(f"secret field {f.key!r} must use password input")
    missing = REQUIRED_KEYS_BY_KIND.get(kind, frozenset()) - seen
    if missing:
        raise _invalid(f"kind {kind} requires fields: {sorted(missing)}")
    return fields


def _url_ok(url: str, *, loopback_test: bool) -> bool:
    """https always; plain-http only for explicit loopback_test scopes."""
    if url.startswith("https://"):
        return True
    return loopback_test and url.startswith(
        ("http://127.0.0.1", "http://localhost", "http://[::1]")
    )


def validate_target_policy(kind: str, policy: TargetPolicy) -> TargetPolicy:
    http_kinds = ("http_basic", "api_key_header", "bearer_token")
    loopback_test = policy.network_scope == "loopback_test"
    if (kind in http_kinds or kind == "oauth2") and not _url_ok(
        policy.base_url, loopback_test=loopback_test
    ):
        raise _invalid("target_policy.base_url must be an https:// origin")
    if kind in http_kinds and not policy.allowed_path_prefixes:
        raise _invalid("target_policy.allowed_path_prefixes must not be empty")
    for prefix in policy.allowed_path_prefixes:
        if not prefix.startswith("/") or ".." in prefix or "\\" in prefix:
            raise _invalid(f"path prefix {prefix!r} must start with / and stay relative")
    for method in policy.allowed_methods:
        if method not in ALLOWED_HTTP_METHODS:
            raise _invalid(f"method {method!r} not allowed (use {ALLOWED_HTTP_METHODS})")
    if kind == "api_key_header" and (
        not policy.header_name or not HEADER_NAME_RE.match(policy.header_name)
    ):
        raise _invalid("api_key_header requires a valid target_policy.header_name")
    if kind == "oauth2":
        if not _url_ok(policy.authorization_url or "", loopback_test=loopback_test):
            raise _invalid("oauth2 requires https:// target_policy.authorization_url")
        if not _url_ok(policy.token_url or "", loopback_test=loopback_test):
            raise _invalid("oauth2 requires https:// target_policy.token_url")
    if kind == "client_credentials" and not _url_ok(
        policy.token_url or "", loopback_test=loopback_test
    ):
        raise _invalid("client_credentials requires https:// target_policy.token_url")
    if policy.allow_cross_origin_redirect:
        raise _invalid("cross-origin redirects are not supported in this release")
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
        cleaned[f.key] = text
    return cleaned


def expires_at_from_policy(policy: RotationPolicy, now: int) -> int | None:
    if policy.expires_after_days and policy.expires_after_days > 0:
        return now + policy.expires_after_days * 86400
    return None
