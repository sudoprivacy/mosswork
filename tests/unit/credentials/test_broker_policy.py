"""tests/unit/credentials/test_broker_policy.py — deny-before-network policy.

Every negative case asserts that the (mocked) HTTP client is never invoked:
denials must happen before any network I/O (plan §12.2).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from octop.infra.credentials.broker import CredentialBroker
from octop.infra.credentials.vault import LocalEncryptedAdapter
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.audit import AuditRepo
from octop.infra.db.repos.credentials import (
    CredentialBindingRepo,
    CredentialRepo,
    CredentialTemplateRepo,
)
from octop.infra.db.repos.secrets import SecretRepo
from octop.infra.db.repos.users import UserRepo
from octop.infra.errors import ErrorCode, MossworkError

AGENT = "AG_POLICY"


@pytest.fixture
def env(tmp_path: Path):
    db = SqlitePool(tmp_path / "b.db")
    run_migrations(db)
    secrets = SecretRepo(db)
    templates = CredentialTemplateRepo(db)
    creds = CredentialRepo(db)
    bindings = CredentialBindingRepo(db)
    audit = AuditRepo(db)
    vault = LocalEncryptedAdapter(db, secrets)
    broker = CredentialBroker(
        template_repo=templates,
        credential_repo=creds,
        binding_repo=bindings,
        vault=vault,
        audit=audit,
    )
    user_repo = UserRepo(db)
    user_repo.create(username="alice", password_hash="h", role="user")
    user_id = user_repo.get_by_username("alice").id
    return {
        "db": db,
        "templates": templates,
        "creds": creds,
        "bindings": bindings,
        "audit": audit,
        "broker": broker,
        "user_id": user_id,
    }


def _mk_template(env: dict, template_id: str, *, policy_extra: dict[str, Any] | None = None):
    policy = {
        "base_url": "https://orders.example.com",
        "allowed_path_prefixes": ["/api/v1/orders/"],
        "allowed_methods": ["GET"],
    }
    if policy_extra:
        policy.update(policy_extra)
    return env["templates"].create(
        template_id=template_id,
        owner_type="user",
        name_json=json.dumps({"zh": "n", "en": "n"}),
        description_json="{}",
        kind="http_basic",
        delivery="brokered_http",
        fields_json="[]",
        target_policy_json=json.dumps(policy),
        consumer_types_json='["agent_skill","cron_job"]',
        test_operation_json=None,
        rotation_policy_json=None,
        created_by="admin",
    )


def _mk_credential_and_binding(env: dict, template_id: str, alias="orders", *, payload=None):
    row = env["creds"].create(
        template_id=template_id,
        owner_user_id=env["user_id"],
        display_name="d",
        scope_type="user",
        expires_at=None,
        created_by="alice",
    )
    env["broker"]._vault.put_version(
        row.id, 1, payload if payload is not None else {"username": "u", "password": "p"}
    )
    from unittest.mock import AsyncMock

    env["broker"]._skill_digest = AsyncMock(return_value=(template_id, "d"))
    env["bindings"].create_or_replace(
        credential_db_id=row.id,
        consumer_type="agent_skill",
        consumer_id="skill-x",
        agent_id=AGENT,
        binding_alias=alias,
        user_id=env["user_id"],
        requirement_id=alias,
        requirement_digest="d",
        created_by="alice",
    )
    return row


def _execute(env: dict, **kw: Any) -> str:
    params = {
        "agent_id": AGENT,
        "user_id": env["user_id"],
        "binding_alias": "orders",
        "method": "GET",
        "path": "/api/v1/orders/1",
    }
    params.update(kw)
    import asyncio

    from octop.infra.credentials.dialog import credential_scope
    from octop.infra.credentials.execution import SkillCall, skill_call

    scope = credential_scope.set("test")
    token = skill_call.set(SkillCall(env["user_id"], AGENT, "test", "skill-x", "orders", "d"))
    try:
        params.setdefault("skill", "skill-x")
        return asyncio.run(env["broker"].execute(**params))
    finally:
        skill_call.reset(token)
        credential_scope.reset(scope)


@pytest.mark.parametrize("kind", ["oauth2", "client_credentials"])
@pytest.mark.parametrize(
    ("failure", "expected"),
    [("timeout", None), ("rejected", "token_rejected"), ("invalid", "token_response")],
)
async def test_token_failures_are_distinct(
    env: dict, monkeypatch: pytest.MonkeyPatch, kind: str, failure: str, expected: str | None
):
    _mk_template(env, "token", policy_extra={"token_url": "https://id.example.com/token"})
    env["templates"].update(
        "token",
        version=2,
        kind=kind,
        fields_json='[{"key":"client_id"},{"key":"client_secret"}]',
        test_operation_json='{"path":"/api/v1/orders/1"}',
    )
    row = _mk_credential_and_binding(
        env,
        "token",
        payload={
            "client_id": "client",
            "client_secret": "private-secret",
            "access_token": "old",
            "refresh_token": "refresh",
            "expires_at": 1,
        },
    )
    monkeypatch.setattr(
        "octop.infra.credentials.broker.validate_brokered_url",
        lambda *a, **kw: "https://orders.example.com/api/v1/orders/1",
    )

    async def token_post(self, url, **kwargs):
        assert url == "https://id.example.com/token"
        if failure == "timeout":
            raise httpx.ReadTimeout("private timeout detail")
        return httpx.Response(
            401 if failure == "rejected" else 200,
            request=httpx.Request("POST", url),
            json={"error": "private detail"},
        )

    monkeypatch.setattr(httpx.AsyncClient, "post", token_post)
    with pytest.raises(MossworkError) as caught:
        await env["broker"].execute_test(
            credential=row,
            username="alice",
        )
    err = caught.value
    if expected:
        assert err.code == ErrorCode.CREDENTIAL_BROKER_DENIED
        assert err.details["issue"] == expected
    else:
        assert err.code == ErrorCode.CREDENTIAL_TEST_REQUEST_FAILED and err.status == 502
    for locale in ("zh", "en"):
        message = err.localized_message(locale)
        assert "private" not in message and "{reason}" not in message
        if expected:
            assert ("令牌" if locale == "zh" else "token") in message


@pytest.mark.parametrize(
    ("kind", "fields", "issue", "text"),
    [
        ("http_basic", "[]", "missing_auth_role", "认证用途"),
        ("http_basic", '[{"key":"username"}]', "missing_auth_value", "未填写"),
        ("oauth2", "[]", "oauth2_unauthorized", "OAuth2"),
    ],
)
async def test_auth_configuration_errors(
    env: dict, monkeypatch: pytest.MonkeyPatch, kind: str, fields: str, issue: str, text: str
):
    _mk_template(env, "auth")
    env["templates"].update(
        "auth",
        version=2,
        kind=kind,
        fields_json=fields,
        test_operation_json='{"path":"/api/v1/orders/1"}',
    )
    row = _mk_credential_and_binding(env, "auth", payload={"username": ""})
    monkeypatch.setattr(
        "octop.infra.credentials.broker.validate_brokered_url",
        lambda *a, **kw: "https://orders.example.com/api/v1/orders/1",
    )
    with pytest.raises(MossworkError) as caught:
        await env["broker"].execute_test(credential=row, username="alice")
    assert caught.value.details["issue"] == issue
    assert text in caught.value.localized_message("zh")
    assert "authentication failed" not in caught.value.localized_message("en")


def test_no_binding_denies_before_network(env: dict, monkeypatch: pytest.MonkeyPatch):
    calls = []
    monkeypatch.setattr("httpx.AsyncClient.request", lambda *a, **k: calls.append(1))
    assert _execute(env, binding_alias="missing").startswith("Error:")
    assert calls == []


def test_revoked_credential_denies_before_network(env: dict, monkeypatch: pytest.MonkeyPatch):
    _mk_template(env, "t1")
    row = _mk_credential_and_binding(env, "t1")
    env["creds"].set_status(row.id, "revoked")
    calls = []
    monkeypatch.setattr("httpx.AsyncClient.request", lambda *a, **k: calls.append(1))
    assert _execute(env).startswith("Error:")
    assert calls == []


def test_expired_credential_denies_before_network(env: dict, monkeypatch: pytest.MonkeyPatch):
    _mk_template(env, "t2")
    row = _mk_credential_and_binding(env, "t2")
    env["creds"].set_current_version(row.id, 1)
    with env["db"].transaction() as conn:
        conn.execute("UPDATE credentials SET expires_at = 1 WHERE id = ?", (row.id,))
    calls = []
    monkeypatch.setattr("httpx.AsyncClient.request", lambda *a, **k: calls.append(1))
    assert _execute(env).startswith("Error:")
    assert calls == []


def test_unauthorized_method_and_path_denied(env: dict, monkeypatch: pytest.MonkeyPatch):
    _mk_template(env, "t3")
    _mk_credential_and_binding(env, "t3")
    calls = []
    monkeypatch.setattr("httpx.AsyncClient.request", lambda *a, **k: calls.append(1))
    assert _execute(env, method="POST").startswith("Error:")
    assert _execute(env, path="/api/v2/other/1").startswith("Error:")
    assert _execute(env, path="/../admin").startswith("Error:")
    assert _execute(env, path="api/v1/orders/1").startswith("Error:")
    assert calls == []


def test_needs_review_binding_denied(env: dict, monkeypatch: pytest.MonkeyPatch):
    _mk_template(env, "t4")
    _mk_credential_and_binding(env, "t4")
    row = env["bindings"].find_active_by_alias("orders", AGENT)[0]
    env["bindings"].set_status(row.binding_id, "needs_review")
    calls = []
    monkeypatch.setattr("httpx.AsyncClient.request", lambda *a, **k: calls.append(1))
    assert _execute(env).startswith("Error:")
    assert calls == []


def test_ambiguous_alias_denied(env: dict, monkeypatch: pytest.MonkeyPatch):
    _mk_template(env, "t5")
    _mk_credential_and_binding(env, "t5")
    env["bindings"].create_or_replace(
        credential_db_id=env["creds"].list_admin()[0].id,
        consumer_type="cron_job",
        consumer_id="cron-1",
        agent_id=AGENT,
        binding_alias="orders",
        user_id=env["user_id"],
        requirement_id=None,
        requirement_digest="d",
        created_by="alice",
    )
    calls = []
    monkeypatch.setattr("httpx.AsyncClient.request", lambda *a, **k: calls.append(1))
    assert _execute(env).startswith("Error:")
    assert calls == []


def test_non_https_base_url_rejected(env: dict, monkeypatch: pytest.MonkeyPatch):
    _mk_template(env, "t6", policy_extra={"base_url": "http://orders.example.com"})
    _mk_credential_and_binding(env, "t6")
    calls = []
    monkeypatch.setattr("httpx.AsyncClient.request", lambda *a, **k: calls.append(1))
    assert _execute(env).startswith("Error:")
    assert calls == []


def test_private_and_loopback_hosts_rejected(env: dict, monkeypatch: pytest.MonkeyPatch):
    for i, host in enumerate(("127.0.0.1", "10.0.0.5", "169.254.169.254", "192.168.1.1")):
        _mk_template(env, f"t7{i}", policy_extra={"base_url": f"https://{host}"})
        _mk_credential_and_binding(env, f"t7{i}")
    calls = []
    monkeypatch.setattr("httpx.AsyncClient.request", lambda *a, **k: calls.append(1))
    for i in range(4):
        assert _execute(env, binding_alias="orders" if i == 0 else "orders").startswith("Error:")
    assert calls == []


def test_query_limit_enforced(env: dict, monkeypatch: pytest.MonkeyPatch):
    _mk_template(env, "t8")
    _mk_credential_and_binding(env, "t8")
    calls = []
    monkeypatch.setattr("httpx.AsyncClient.request", lambda *a, **k: calls.append(1))
    big = {f"k{i}": "v" for i in range(17)}
    assert _execute(env, query=big).startswith("Error:")
    assert calls == []


def test_deny_audited_without_secrets(env: dict, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("httpx.AsyncClient.request", lambda *a, **k: None)
    _execute(env, binding_alias="missing")
    rows = env["audit"].query(action_prefix="credential.broker.deny")
    assert rows and rows[0].action == "credential.broker.deny"
    for row in rows:
        payload = row.payload or ""
        assert payload != "u" or "password" not in payload


async def test_zentao_login_is_scoped_to_owner_version_and_site(env, monkeypatch):
    from dataclasses import replace

    from octop.infra.credentials.builtins import compatible_service
    from octop.infra.credentials.fields import DEFAULT_FIELDS_BY_KIND
    from octop.infra.credentials.models import TargetPolicy

    template = _mk_template(env, "zentao-api")
    assert not compatible_service(template.template_id, template)
    template = replace(
        template,
        delivery="zentao_token",
        fields_json=json.dumps([f.model_dump() for f in DEFAULT_FIELDS_BY_KIND["http_basic"]]),
    )
    assert compatible_service(template.template_id, template)
    row = _mk_credential_and_binding(env, "zentao-api")
    calls = []

    def login(request):
        calls.append(str(request.url))
        assert request.method == "POST" and "authorization" not in request.headers
        assert json.loads(request.content) == {"account": "demo", "password": "private"}
        if len(calls) == 4:
            return httpx.Response(
                200,
                json={"status": "success", "token": "at_test"},
                headers={"Set-Cookie": "zentaosid=testsession; HttpOnly"},
            )
        return httpx.Response(200, json={"status": "success", "token": f"token-{len(calls)}"})

    monkeypatch.setattr(
        "octop.infra.credentials.broker.service_transport", lambda url: httpx.MockTransport(login)
    )

    async def headers(owner, version, site, upload=False):
        return await env["broker"]._auth_headers(
            template,
            TargetPolicy(base_url=site),
            replace(row, current_version=version),
            {"username": "demo", "password": "private"},
            user_id=owner,
            file_upload=upload,
        )

    site = "https://example.com:8443/zentao"
    assert await headers(1, 1, site) == {"Token": "token-1"}
    assert await headers(1, 1, site) == {"Token": "token-1"}
    assert await headers(2, 1, site) == {"Token": "token-2"}
    assert await headers(2, 2, site) == {"Token": "token-3"}
    assert await headers(2, 2, site, upload=True) == {"Token": "token-3"}
    assert await headers(2, 2, site + "/other") == {"Token": "at_test"}
    assert await headers(2, 2, site + "/other", upload=True) == {"Token": "ss_testsession"}
    assert await headers(2, 2, site + "/other") == {"Token": "at_test"}
    assert calls[0] == site + "/api.php/v2/users/login"


@pytest.mark.parametrize("collision", [False, True])
def test_legacy_test_and_business_requests_share_destination(env, monkeypatch, collision):
    import asyncio
    from unittest.mock import AsyncMock

    _mk_template(env, "site", policy_extra={"base_url": "https://1.1.1.1"})
    fields = [{"key": "username"}, {"key": "password"}]
    if collision:
        fields.append({"key": "base_url", "input_type": "password", "secret": True})
    env["templates"].update(
        "site",
        version=2,
        fields_json=json.dumps(fields),
        test_operation_json='{"path":"/api/v1/orders/1"}',
    )
    row = _mk_credential_and_binding(
        env,
        "site",
        payload={
            "username": "alice",
            "password": "pass",
            "base_url": "private" if collision else "https://8.8.8.8:8443/site/",
        },
    )
    urls = []

    def respond(request):
        urls.append(str(request.url))
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(
        "octop.infra.credentials.broker.pinned_https_transport",
        AsyncMock(return_value=httpx.MockTransport(respond)),
    )
    assert asyncio.run(env["broker"].execute_test(credential=row, username="alice"))[0] == 200
    assert json.loads(_execute(env)) == {"ok": True}
    site = "https://1.1.1.1" if collision else "https://8.8.8.8:8443/site"
    assert urls == [site + "/api/v1/orders/1"] * 2
