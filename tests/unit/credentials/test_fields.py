"""tests/unit/credentials/test_fields.py"""

from __future__ import annotations

import pytest

from octop.infra.credentials.fields import (
    DEFAULT_FIELDS_BY_KIND,
    REQUIRED_AUTH_ROLES_BY_KIND,
    auth_key,
    credential_values,
    expires_at_from_policy,
    missing_auth_roles,
    validate_consumer_types,
    validate_field_values,
    validate_kind,
    validate_owner_type,
    validate_target_policy,
    validate_template_fields,
)
from octop.infra.credentials.models import RotationPolicy, TargetPolicy, TemplateField
from octop.infra.errors import ErrorCode, MossworkError


def _policy(**kw) -> TargetPolicy:
    base = {
        "base_url": "https://orders.example.com",
        "allowed_path_prefixes": ["/api/v1/orders/"],
        "allowed_methods": ["GET"],
    }
    base.update(kw)
    return TargetPolicy(**base)


def _field(key: str, **kw) -> TemplateField:
    return TemplateField(key=key, label={"zh": key, "en": key}, **kw)


def test_default_field_sets_cover_all_kinds():
    assert set(DEFAULT_FIELDS_BY_KIND) == {
        "http_basic",
        "api_key_header",
        "bearer_token",
        "oauth2",
        "client_credentials",
    }
    for kind, fields in DEFAULT_FIELDS_BY_KIND.items():
        assert fields[0].input_type == "url"
        roles = {f.auth_role for f in fields[1:]}
        assert roles == set(REQUIRED_AUTH_ROLES_BY_KIND[kind])


def test_admin_can_add_and_remove_optional_fields():
    fields = [*_DEFAULT_FIELDS("http_basic"), _field("note")]
    assert validate_template_fields("http_basic", fields) == fields
    assert validate_template_fields("http_basic", _DEFAULT_FIELDS("http_basic"))


def _DEFAULT_FIELDS(kind: str) -> list[TemplateField]:
    return [f.model_copy() for f in DEFAULT_FIELDS_BY_KIND[kind]]


def test_custom_address_uses_policy_default_and_validates_overrides():
    fields = _DEFAULT_FIELDS("api_key_header")
    fields[0].key = "site"
    policy = _policy()
    values = {"api_key": "key"}
    assert credential_values(fields, policy, values) == {**values, "base_url": policy.base_url}
    assert credential_values(fields, policy, {**values, "site": "https://example.com/app/"}) == {
        **values,
        "base_url": "https://example.com/app",
    }
    for invalid in ({"site": "http://insecure"}, {"base_url": "https://example.com"}):
        with pytest.raises(MossworkError):
            credential_values(fields, policy, {**values, **invalid})


def test_address_cannot_supply_auth_role_or_overwrite_another_field():
    address = _field("token", input_type="url", required=True)
    assert auth_key([address], "token") is None
    with pytest.raises(MossworkError) as exc:
        validate_template_fields("bearer_token", [address, _field("base_url")])
    assert exc.value.details["issue"] == "field_key_reserved"


def test_removing_preset_field_is_allowed_and_reported_via_missing_roles():
    # Presets are convenience only — removing any field passes validation.
    fields = [f for f in _DEFAULT_FIELDS("http_basic") if f.key != "password"]
    assert validate_template_fields("http_basic", fields) == fields
    # The gap is observable for editor warnings / broker denial instead.
    assert missing_auth_roles("http_basic", fields) == ["password"]
    assert missing_auth_roles("http_basic", _DEFAULT_FIELDS("http_basic")) == []
    assert missing_auth_roles("http_basic", []) == ["username", "password"]


def test_renaming_preset_key_keeps_auth_role():
    fields = _DEFAULT_FIELDS("http_basic")
    fields[1] = fields[1].model_copy(update={"key": "user_name"})
    assert validate_template_fields("http_basic", fields) == fields
    assert missing_auth_roles("http_basic", fields) == []


def test_auth_role_validity_and_uniqueness():
    # Invalid roles are rejected at the model layer (same convention as input_type).
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        _field("x", auth_role="bogus")
    # The same role may only be carried by one field.
    with pytest.raises(MossworkError):
        validate_template_fields(
            "http_basic", [*_DEFAULT_FIELDS("http_basic"), _field("x", auth_role="username")]
        )


@pytest.mark.parametrize(
    "field",
    [
        _field("BadKey"),
        _field("1key"),
        _field("key with space"),
        _field("authorization"),
        _field("vault_ref"),
    ],
)
def test_invalid_field_keys_rejected(field: TemplateField):
    with pytest.raises(MossworkError):
        validate_template_fields("http_basic", [*_DEFAULT_FIELDS("http_basic"), field])


def test_duplicate_keys_rejected():
    fields = [*_DEFAULT_FIELDS("bearer_token"), _field("token")]
    with pytest.raises(MossworkError):
        validate_template_fields("bearer_token", fields)


def test_secret_field_must_use_password_input():
    fields = [
        _field("password", input_type="text", secret=True),
        _field("username"),
    ]
    with pytest.raises(MossworkError):
        validate_template_fields("http_basic", fields)


def test_field_count_capped():
    extra = [_field(f"opt{i}") for i in range(11)]
    with pytest.raises(MossworkError):
        validate_template_fields("http_basic", [*_DEFAULT_FIELDS("http_basic"), *extra])


def test_target_policy_requires_https_and_prefixes():
    with pytest.raises(MossworkError) as ei:
        validate_target_policy("http_basic", _policy(base_url="http://insecure"))
    # Structured issue code feeds the localized sub-reason (P3).
    assert ei.value.details["issue"] == "base_url_https"
    with pytest.raises(MossworkError):
        validate_target_policy("http_basic", _policy(base_url=""))
    with pytest.raises(MossworkError):
        validate_target_policy("http_basic", _policy(allowed_path_prefixes=[]))
    with pytest.raises(MossworkError):
        validate_target_policy("http_basic", _policy(allowed_path_prefixes=["api/"]))
    with pytest.raises(MossworkError):
        validate_target_policy("http_basic", _policy(allowed_path_prefixes=["/a/../b"]))
    with pytest.raises(MossworkError):
        validate_target_policy("http_basic", _policy(allowed_methods=["TRACE"]))


def test_loopback_test_scope_allows_plain_http_loopback_only():
    ok = _policy(base_url="http://127.0.0.1:8080", network_scope="loopback_test")
    assert validate_target_policy("http_basic", ok) is ok
    with pytest.raises(MossworkError):
        # loopback_test does not open arbitrary http targets
        validate_target_policy(
            "http_basic", _policy(base_url="http://example.com", network_scope="loopback_test")
        )


def test_api_key_header_requires_valid_header_name():
    ok = _policy(header_name="X-Api-Key")
    assert validate_target_policy("api_key_header", ok) is ok
    with pytest.raises(MossworkError):
        validate_target_policy("api_key_header", _policy(header_name=None))
    with pytest.raises(MossworkError):
        validate_target_policy("api_key_header", _policy(header_name="Bad Header: x"))


def test_oauth2_and_client_credentials_require_token_urls():
    with pytest.raises(MossworkError):
        validate_target_policy("oauth2", _policy(authorization_url=None, token_url=None))
    with pytest.raises(MossworkError):
        validate_target_policy(
            "oauth2",
            _policy(
                authorization_url="https://idp.example.com/authorize",
                token_url="http://idp.example.com/token",
            ),
        )
    with pytest.raises(MossworkError):
        validate_target_policy("client_credentials", _policy(token_url=None))
    ok = _policy(
        base_url="https://api.example.com",
        authorization_url="https://idp.example.com/authorize",
        token_url="https://idp.example.com/token",
    )
    assert validate_target_policy("oauth2", ok) is ok


def test_cross_origin_redirect_rejected():
    with pytest.raises(MossworkError):
        validate_target_policy("http_basic", _policy(allow_cross_origin_redirect=True))


def test_enums():
    assert validate_owner_type("user") == "user"
    with pytest.raises(MossworkError):
        validate_owner_type("team")
    assert validate_kind("http_basic") == "http_basic"
    with pytest.raises(MossworkError):
        validate_kind("basic")
    assert validate_consumer_types(["cron_job", "agent_skill"]) == [
        "agent_skill",
        "cron_job",
    ]
    with pytest.raises(MossworkError):
        validate_consumer_types(["nonsense"])


def test_field_values_required_extra_and_length():
    fields = [
        _field("username", required=True),
        _field("password", required=True, input_type="password", secret=True),
        _field("region", required=False),
    ]
    with pytest.raises(MossworkError) as ei:
        validate_field_values(fields, {"username": "u"})
    assert ei.value.code == ErrorCode.CREDENTIAL_FIELD_INVALID

    with pytest.raises(MossworkError):
        validate_field_values(fields, {"username": "u", "password": "p", "extra": "x"})

    with pytest.raises(MossworkError):
        validate_field_values(fields, {"username": "u", "password": "x" * 513})

    cleaned = validate_field_values(fields, {"username": " u ", "password": "p"})
    assert cleaned == {"username": "u", "password": "p"}


def test_expires_at_from_policy():
    assert expires_at_from_policy(RotationPolicy(), 1000) is None
    assert expires_at_from_policy(RotationPolicy(expires_after_days=2), 1000) == 173_800
