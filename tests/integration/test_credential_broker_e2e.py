"""tests/integration/test_credential_broker_e2e.py — the 15-cell E2E matrix.

Plan §12.1: every owner-type (user/department/company) × every auth kind
(http_basic / api_key_header / bearer_token / oauth2 / client_credentials)
goes through the full chain — template → credential → (oauth2 authorization)
→ binding → brokered call — against a controlled local server that asserts it
received the correct authentication material. Skill and cron consumer paths,
rotation, revocation and safety negatives ride the same fixtures.
"""

from __future__ import annotations

import base64
import json
import urllib.parse
from pathlib import Path
from typing import Any

import httpx
import pytest

from octop.infra.credentials.broker import CredentialBroker
from octop.infra.credentials.builtins import seed_templates
from octop.infra.credentials.models import (
    CredentialCreateBody,
    TemplateCreateBody,
    TemplatePatchBody,
)
from octop.infra.credentials.service import CredentialService
from octop.infra.credentials.ssrf_guard import LOOPBACK_TEST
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
from tests.support.credential_test_server import ControlledCredentialServer as ControlledServer

AGENT = "AG_E2E"

KINDS = ["http_basic", "api_key_header", "bearer_token", "oauth2", "client_credentials"]
SCOPES = ["user", "department", "company"]


# ------------------------------------------------------------------- fixtures
@pytest.fixture
async def server():
    srv = ControlledServer()
    await srv.start()
    yield srv
    await srv.stop()


@pytest.fixture
def env(tmp_path: Path):
    db = SqlitePool(tmp_path / "e2e.db")
    run_migrations(db)
    user_id = UserRepo(db).create(username="alice", password_hash="h", role="user")
    return _credential_env(db, user_id)


def _credential_env(db, user_id):
    secrets = SecretRepo(db)
    templates = CredentialTemplateRepo(db)
    creds = CredentialRepo(db)
    bindings = CredentialBindingRepo(db)
    audit = AuditRepo(db)
    vault = LocalEncryptedAdapter(db, secrets)
    service = CredentialService(
        template_repo=templates,
        credential_repo=creds,
        binding_repo=bindings,
        vault=vault,
        audit=audit,
        bridge=None,
    )
    broker = CredentialBroker(
        template_repo=templates,
        credential_repo=creds,
        binding_repo=bindings,
        vault=vault,
        audit=audit,
        skill_digest=None,
        public_origin="http://127.0.0.1:1",
    )
    return {
        "db": db,
        "templates": templates,
        "creds": creds,
        "bindings": bindings,
        "audit": audit,
        "vault": vault,
        "service": service,
        "broker": broker,
        "user_id": user_id,
    }


KIND_FIELD_VALUES = {
    "http_basic": {"username": "e2e-user", "password": "e2e-pass"},
    "api_key_header": {"api_key": "e2e-key"},
    "bearer_token": {"token": "e2e-token"},
    "oauth2": {"client_id": "cc-oauth-id", "client_secret": "cc-oauth-secret"},
    "client_credentials": {"client_id": "cc-id", "client_secret": "cc-secret"},
}

KIND_POLICY = {
    "http_basic": {"base_url": "", "allowed_path_prefixes": ["/api/"]},
    "api_key_header": {
        "base_url": "",
        "allowed_path_prefixes": ["/api/"],
        "header_name": "X-Api-Key",
    },
    "bearer_token": {"base_url": "", "allowed_path_prefixes": ["/api/"]},
    "oauth2": {
        "base_url": "",
        "allowed_path_prefixes": ["/api/"],
        "authorization_url": "/oauth2/authorize",
        "token_url": "/oauth2/token",
    },
    "client_credentials": {
        "base_url": "",
        "allowed_path_prefixes": ["/api/"],
        "token_url": "/oauth2/token",
    },
}

_ENDPOINT_PATHS = {"authorization_url": "/oauth2/authorize", "token_url": "/oauth2/token"}


def _fields_for(kind: str) -> list[dict[str, Any]]:
    from octop.infra.credentials.fields import DEFAULT_FIELDS_BY_KIND

    return [f.model_dump() for f in DEFAULT_FIELDS_BY_KIND[kind]]


async def _setup(env: dict, server: ControlledServer, scope: str, kind: str):
    """Build template + credential (+oauth2 authorization) for one matrix cell."""
    template_id = f"e2e-{scope}-{kind}"
    policy = dict(KIND_POLICY[kind])
    if policy.get("base_url") == "":
        policy["base_url"] = server.base_url
    for key, suffix in _ENDPOINT_PATHS.items():
        if key in policy and policy[key].startswith("/"):
            policy[key] = server.base_url + suffix
    policy["network_scope"] = LOOPBACK_TEST
    env["templates"].create(
        template_id=template_id,
        owner_type=scope,
        name_json=json.dumps({"zh": template_id, "en": template_id}),
        description_json="{}",
        kind=kind,
        delivery="brokered_http",
        fields_json=json.dumps(_fields_for(kind), ensure_ascii=False),
        target_policy_json=json.dumps(policy),
        consumer_types_json='["agent_skill","cron_job"]',
        test_operation_json=json.dumps({"method": "GET", "path": "/api/basic"}),
        rotation_policy_json=None,
        created_by="admin",
    )
    if scope == "user":
        credential = await env["service"].create_user_credential(
            env["user_id"],
            "alice",
            CredentialCreateBody(
                template_id=template_id,
                display_name=f"{scope}-{kind}",
                field_values=KIND_FIELD_VALUES[kind],
            ),
        )
        row = env["creds"].get(credential["credential_id"])
    else:
        row = env["creds"].create(
            template_id=template_id,
            owner_user_id=env["user_id"],
            display_name=f"{scope}-{kind}",
            scope_type=scope,
            expires_at=None,
            created_by="admin",
        )
        env["vault"].put_version(row.id, 1, KIND_FIELD_VALUES[kind])
        if scope == "department":
            env["creds"].set_department_links(row.id, ["dept-e2e"])
    if kind == "oauth2":
        url = await env["broker"].build_authorization_url(row, env["user_id"], "alice")
        # Simulate the user approving at the provider: follow the authorize URL.
        import httpx

        async with httpx.AsyncClient(follow_redirects=False) as client:
            response = await client.get(url)
        assert response.status_code == 302
        location = response.headers["location"]
        query = urllib.parse.parse_qs(location.split("?", 1)[1])
        await env["broker"].complete_authorization(row, code=query["code"][0])
    return row


def _bind(env: dict, row: Any, *, consumer_type="agent_skill", alias="orders", agent_id=AGENT):
    if consumer_type == "cron_job":
        # cron bindings carry the live template policy snapshot as digest
        from octop.infra.credentials.models import TargetPolicy
        from octop.infra.credentials.policy_digest import policy_digest

        template = env["templates"].get(row.template_id)
        digest = policy_digest(
            template.kind, TargetPolicy.model_validate_json(template.target_policy_json)
        )
    else:
        digest = "d"
    from unittest.mock import AsyncMock

    env["broker"]._skill_digest = AsyncMock(return_value=(row.template_id, digest))
    binding = env["bindings"].create_or_replace(
        credential_db_id=row.id,
        consumer_type=consumer_type,
        consumer_id="skill-x" if consumer_type == "agent_skill" else "cron-1",
        agent_id=agent_id,
        binding_alias=alias,
        user_id=env["user_id"],
        requirement_id=alias if consumer_type == "agent_skill" else None,
        requirement_digest=digest,
        created_by="alice",
    )
    env["bound"] = binding
    return binding


async def _call(env: dict, **kw: Any) -> str:
    params = {
        "agent_id": AGENT,
        "user_id": env["user_id"],
        "binding_alias": "orders",
        "method": "GET",
        "path": "/api/basic",
    }
    params.update(kw)
    from types import SimpleNamespace

    from octop.infra.credentials.dialog import credential_scope
    from octop.infra.credentials.execution import (
        CronAuthorization,
        SkillCall,
        cron_authorization,
        skill_call,
    )

    binding = env["bound"]
    uid = env["user_id"]
    if binding.consumer_type == "cron_job":
        ids = (binding.binding_id,)
        row = SimpleNamespace(user_id=uid, agent_id=AGENT, credential_binding_ids=ids)
        cron = cron_authorization.set(
            CronAuthorization("cron-1", AGENT, uid, ids, SimpleNamespace(get=lambda _: row))
        )
        try:
            return await env["broker"].execute(**params)
        finally:
            cron_authorization.reset(cron)
    scope = credential_scope.set("test")
    token = skill_call.set(SkillCall(uid, AGENT, "test", "skill-x", "orders", "d"))
    try:
        params.setdefault("skill", "skill-x")
        return await env["broker"].execute(**params)
    finally:
        skill_call.reset(token)
        credential_scope.reset(scope)


@pytest.mark.parametrize("declarations", [None, [], ["orders", "other"]])
async def test_missing_or_ambiguous_legacy_requirement_denies_call(env, server, declarations):
    from unittest.mock import AsyncMock

    row = await _setup(env, server, "user", "http_basic")
    binding = _bind(env, row)
    with env["db"].transaction() as conn:
        conn.execute(
            "UPDATE credential_bindings SET requirement_id=NULL WHERE binding_id=?",
            (binding.binding_id,),
        )
    meta = (
        None
        if declarations is None
        else {
            "mosswork": {
                "credential_requirements": [
                    {"id": name, "template_ref": row.template_id} for name in declarations
                ]
            }
        }
    )
    env["broker"]._skill_metadata = AsyncMock(return_value=meta)
    assert (await _call(env)).startswith("Error:")
    assert env["bindings"].get(binding.binding_id).status == "needs_review"
    assert not server.requests


KIND_EXPECTED_PATH = {
    "http_basic": "/api/basic",
    "api_key_header": "/api/header",
    "bearer_token": "/api/bearer",
    "oauth2": "/api/bearer",
    "client_credentials": "/api/bearer",
}


# ---------------------------------------------------------------- 15-cell matrix
@pytest.mark.parametrize("scope", SCOPES)
@pytest.mark.parametrize("kind", KINDS)
async def test_full_chain_all_scopes_all_kinds(
    env: dict, server: ControlledServer, scope: str, kind: str
):
    row = await _setup(env, server, scope, kind)
    _bind(env, row)
    target = KIND_EXPECTED_PATH[kind]
    result = await _call(env, path=target)
    assert "ok" in result.lower(), (scope, kind, result)
    auth = server.auth_of(target)
    assert auth is not None
    if kind == "http_basic":
        expected = "Basic " + base64.b64encode(b"e2e-user:e2e-pass").decode()
        assert auth["authorization"] == expected
    elif kind == "api_key_header":
        assert auth["x_api_key"] == "e2e-key"
    elif kind == "bearer_token":
        assert auth["authorization"] == "Bearer e2e-token"
    elif kind == "oauth2":
        assert auth["authorization"] == "Bearer oauth-at"
    else:
        assert auth["authorization"] == "Bearer cc-at"


@pytest.fixture
def service_requests(monkeypatch):
    requests = []

    def respond(request):
        requests.append(request)
        if request.url.path == "/oauth2/token":
            data = urllib.parse.parse_qs(request.content.decode())
            grant = data["grant_type"][0]
            return httpx.Response(
                200,
                json={
                    "access_token": grant,
                    "refresh_token": "refresh",
                    "expires_in": 0 if grant == "authorization_code" else 3600,
                },
            )
        if request.url.path.endswith("/users/login"):
            return httpx.Response(200, json={"status": "success", "token": "zen-token"})
        return httpx.Response(200, json={"ok": True})

    transport = httpx.MockTransport(respond)
    monkeypatch.setattr("octop.infra.credentials.broker.service_transport", lambda url: transport)
    # OAuth token exchanges use their own client without a service transport.
    monkeypatch.setattr(
        httpx.AsyncHTTPTransport, "handle_async_request", transport.handle_async_request
    )
    return requests


@pytest.mark.parametrize("key", ["base_url", "service_url"])
@pytest.mark.parametrize("kind", KINDS)
async def test_service_address_through_skill(env, service_requests, kind, key):
    service, broker = env["service"], env["broker"]
    fields = _fields_for(kind)
    fields[0]["key"] = key
    policy = dict(KIND_POLICY[kind])
    for name, suffix in _ENDPOINT_PATHS.items():
        if name in policy:
            policy[name] = "https://id.example.com" + suffix
    body = TemplateCreateBody.model_validate(
        {
            "template_id": "orders",
            "name": {"en": "Orders"},
            "owner_type": "user",
            "kind": kind,
            "fields": fields,
            "target_policy": policy,
            "test_operation": {"path": "/api/check"},
        }
    )
    template = service.create_template(body, "admin")
    assert template["target_policy"]["network_scope"] == "service_https"
    assert template["fields"][0]["key"] == key
    base = "https://orders.example.com/site"
    values = {key: base + "/", **KIND_FIELD_VALUES[kind]}
    result = await service.create_user_credential(
        env["user_id"],
        "alice",
        CredentialCreateBody(template_id="orders", display_name="Orders", field_values=values),
    )
    assert result["base_url"] == base
    row = env["creds"].get(result["credential_id"])
    if kind == "oauth2":
        await broker.complete_authorization(row, code="code")
        row = env["creds"].get(row.credential_id)
    _bind(env, row)
    assert "ok" in await _call(env, path="/api/check")
    request = service_requests[-1]
    assert str(request.url) == base + "/api/check"
    if kind == "api_key_header":
        assert request.headers["X-Api-Key"] == "e2e-key"
    else:
        assert (
            request.headers["Authorization"]
            == {
                "http_basic": "Basic " + base64.b64encode(b"e2e-user:e2e-pass").decode(),
                "bearer_token": "Bearer e2e-token",
                "oauth2": "Bearer refresh_token",
                "client_credentials": "Bearer client_credentials",
            }[kind]
        )


@pytest.mark.parametrize("template_id", ["shareone-api", "zentao-api"])
async def test_builtin_address_edit_and_rotation(env, service_requests, template_id):
    service = env["service"]
    seed_templates(service)
    template = await service.template_detail(template_id, "zh")
    template["fields"][0]["key"] = "site"
    await service.patch_template(
        template_id,
        TemplatePatchBody(revision=template["revision"], fields=template["fields"]),
        "admin",
    )
    base = "https://orders.example.com/site"
    values = {"site": base, **KIND_FIELD_VALUES[template["kind"]]}
    result = await service.create_user_credential(
        env["user_id"],
        "alice",
        CredentialCreateBody(template_id=template_id, display_name="Site", field_values=values),
    )
    row = env["creds"].get(result["credential_id"])
    binding = _bind(env, row)
    updated = {**values, "site": base + "2"}
    status, _ = await env["broker"].execute_test(
        credential=row, username="alice", field_values=updated
    )
    assert status == 200
    assert str(service_requests[-1].url) == updated["site"] + template["test_operation"]["path"]
    service.rotate_credential(env["user_id"], "alice", row.credential_id, updated, None)
    assert env["bindings"].get(binding.binding_id).status == "needs_review"
    _bind(env, env["creds"].get(row.credential_id))
    path = "/api/v1/me" if template_id == "shareone-api" else "/api.php/v2/projects"
    assert "ok" in await _call(env, path=path)
    request = service_requests[-1]
    assert str(request.url) == updated["site"] + path
    if template_id == "shareone-api":
        assert request.headers["X-API-Key"] == "e2e-key"
    else:
        login = service_requests[-2]
        assert str(login.url) == updated["site"] + "/api.php/v2/users/login"
        assert json.loads(login.content) == {"account": "e2e-user", "password": "e2e-pass"}
        assert request.headers["Token"] == "zen-token"


# -------------------------------------------------------------- cron consumer
@pytest.mark.parametrize("kind", KINDS)
async def test_cron_consumer_path(env: dict, server: ControlledServer, kind: str):
    row = await _setup(env, server, "user", kind)
    _bind(env, row, consumer_type="cron_job")
    target = KIND_EXPECTED_PATH[kind]
    result = await _call(env, path=target)
    assert "ok" in result.lower(), (kind, result)


# ------------------------------------------------------ rotation and lifecycle
async def test_rotation_uses_new_values(env: dict, server: ControlledServer):
    row = await _setup(env, server, "user", "http_basic")
    _bind(env, row)
    assert "ok" in (await _call(env)).lower()
    env["vault"].put_version(row.id, 2, {"username": "e2e-user", "password": "new-pass"})
    env["creds"].set_current_version(row.id, 2)
    result = await _call(env)
    assert (
        result.strip().startswith("{")
        or "bad credentials" in result.lower()
        or "ok" in result.lower()
    )
    # The server must have received the new Basic header on the last call.
    expected = "Basic " + base64.b64encode(b"e2e-user:new-pass").decode()
    assert server.auth_of("/api/basic")["authorization"] == expected


async def test_revocation_blocks_before_send(env: dict, server: ControlledServer):
    row = await _setup(env, server, "user", "http_basic")
    _bind(env, row)
    assert "ok" in (await _call(env)).lower()
    before = server.count_at("/api/basic")
    env["creds"].set_status(row.id, "revoked")
    assert (await _call(env)).startswith("Error:")
    assert server.count_at("/api/basic") == before


async def test_oauth2_refresh_after_expiry(env: dict, server: ControlledServer):
    row = await _setup(env, server, "user", "oauth2")
    _bind(env, row)
    assert "ok" in (await _call(env, path="/api/bearer")).lower()
    # Force expiry by backdating acquired_at, then call again → refresh flow.
    fresh = env["creds"].get(row.credential_id)
    assert fresh is not None
    version = env["creds"].get_current_version(fresh.id)
    payload = env["vault"].resolve_for_broker(f"local:{version.credential_version_id}", fresh.id)
    payload["acquired_at"] = 0
    env["vault"].put_version(fresh.id, fresh.current_version + 1, payload)
    env["creds"].set_current_version(fresh.id, fresh.current_version + 1)
    result = await _call(env, path="/api/bearer")
    assert "ok" in result.lower(), result
    refreshed = server.auth_of("/api/bearer")["authorization"]
    assert refreshed in ("Bearer oauth-at", "Bearer oauth-at2")


async def test_unauthorized_oauth2_denied(env: dict, server: ControlledServer):
    row = await _setup(env, server, "user", "oauth2")
    # Reset to the un-authorized state: only client credentials, no token.
    fresh = env["creds"].get(row.credential_id)
    assert fresh is not None
    env["vault"].put_version(fresh.id, fresh.current_version + 1, KIND_FIELD_VALUES["oauth2"])
    env["creds"].set_current_version(fresh.id, fresh.current_version + 1)
    _bind(env, row)
    result = await _call(env, path="/api/bearer")
    assert result.startswith("Error:")
    assert server.count_at("/api/bearer") == 0


async def test_cross_origin_redirect_refused(env: dict, server: ControlledServer):
    row = await _setup(env, server, "user", "http_basic")
    _bind(env, row)
    result = await _call(env, path="/api/redirect-evil")
    assert result.startswith("Error:")
    assert server.count_at("/api/basic") == 0


async def test_same_origin_redirect_followed(env: dict, server: ControlledServer):
    row = await _setup(env, server, "user", "http_basic")
    _bind(env, row)
    result = await _call(env, path="/api/redirect-same")
    assert "ok" in result.lower()
    assert server.count_at("/api/basic") == 1


async def test_skill_digest_change_denies(env: dict, server: ControlledServer):
    row = await _setup(env, server, "user", "http_basic")
    _bind(env, row)
    broker = env["broker"]

    async def changed_digest(agent_id: str, slug: str, requirement_id: str | None):
        return None, "different-digest"

    broker._skill_digest = changed_digest
    result = await _call(env)
    assert result.startswith("Error:")
    assert server.count_at("/api/basic") == 0


async def test_test_operation_runs_guarded(env: dict, server: ControlledServer):
    row = await _setup(env, server, "user", "http_basic")
    status, text = await env["broker"].execute_test(credential=row, username="alice")
    assert status == 200 and "ok" in text.lower()


async def test_no_secret_in_audit(env: dict, server: ControlledServer):
    row = await _setup(env, server, "user", "http_basic")
    _bind(env, row)
    await _call(env)
    rows = env["audit"].query(action_prefix="credential.broker")
    assert rows
    for r in rows:
        blob = (r.payload or "") + (r.target or "")
        assert "e2e-pass" not in blob
        assert "Basic " not in blob


async def test_connector_secret_resolution(env: dict, server: ControlledServer):
    row = await _setup(env, server, "company", "http_basic")
    payload = env["broker"].resolve_connector_secret(row.id)
    assert payload == {"username": "e2e-user", "password": "e2e-pass"}
