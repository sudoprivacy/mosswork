"""tests/integration/test_credential_tools_and_endpoints.py — the missing links.

Covers what the broker-level E2E cannot: the real ``credential_http`` tool
(invoked through the langgraph configurable context like an agent session),
the AgentManager tool injection, and the oauth2 authorize/callback + test
HTTP endpoints end-to-end against the controlled credential server.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from langgraph.config import var_child_runnable_config

from octop.infra.credentials.execution import CronAuthorization, cron_authorization
from tests.support.credential_test_server import ControlledCredentialServer

pytestmark = pytest.mark.anyio


@pytest.fixture
async def env(env_alice_bob_agent, monkeypatch):
    from octop.infra.credentials.service import CredentialService

    monkeypatch.setattr(CredentialService, "_check_network", lambda self, policy: None)
    client, srv, alice_auth, bob_auth, aid = env_alice_bob_agent
    server = ControlledCredentialServer()
    await server.start()
    try:
        yield {
            "client": client,
            "srv": srv,
            "alice": alice_auth,
            "bob": bob_auth,
            "aid": aid,
            "mock": server,
        }
    finally:
        await server.stop()


def _user_id(srv: Any, username: str) -> int:
    row = srv.services.user_repo.get_by_username(username)
    assert row is not None
    return row.id


def _http_basic_fields() -> list[dict[str, Any]]:
    return [
        {
            "key": "username",
            "label": {"zh": "u", "en": "u"},
            "input_type": "text",
            "required": True,
            "secret": False,
        },
        {
            "key": "password",
            "label": {"zh": "p", "en": "p"},
            "input_type": "password",
            "required": True,
            "secret": True,
        },
    ]


async def _mk_template(
    env: dict,
    template_id: str,
    *,
    kind: str = "http_basic",
    extra_policy: dict[str, Any] | None = None,
) -> None:
    from tests.support.auth import auth_header

    admin = await auth_header(env["client"])
    policy: dict[str, Any] = {
        "base_url": env["mock"].base_url,
        "allowed_path_prefixes": ["/api/"],
        "allowed_methods": ["GET"],
        "network_scope": "loopback_test",
    }
    policy.update(extra_policy or {})
    from octop.infra.credentials.fields import DEFAULT_FIELDS_BY_KIND

    r = await env["client"].post(
        "/api/admin/credential-templates",
        headers=admin,
        json={
            "template_id": template_id,
            "owner_type": "user",
            "name": {"zh": template_id, "en": template_id},
            "kind": kind,
            "fields": [f.model_dump() for f in DEFAULT_FIELDS_BY_KIND[kind]],
            "target_policy": policy,
            "test_operation": {"method": "GET", "path": "/api/basic"},
        },
    )
    assert r.status_code == 201, r.text


async def _mk_credential(
    env: dict, auth: dict[str, str], template_id: str, values: dict[str, str]
) -> str:
    r = await env["client"].post(
        "/api/credentials",
        headers=auth,
        json={
            "template_id": template_id,
            "display_name": f"c-{template_id}",
            "field_values": values,
        },
    )
    assert r.status_code == 201, r.text
    return r.json()["credential_id"]


async def _mk_binding(env: dict, auth: dict[str, str], credential_id: str, alias: str) -> str:
    base = f"/api/agents/{env['aid']}/cron"
    task = await env["client"].post(
        base,
        headers=auth,
        json={
            "trigger": "interval:3600",
            "task_type": "agent",
            "prompt": "test",
            "enabled": False,
        },
    )
    assert task.status_code == 201, task.text
    job_id = task.json()["id"]
    r = await env["client"].post(
        "/api/credential-bindings",
        headers=auth,
        json={
            "credential_id": credential_id,
            "consumer_type": "cron_job",
            "consumer_id": job_id,
            "agent_id": env["aid"],
            "binding_alias": alias,
        },
    )
    assert r.status_code == 201, r.text
    binding = r.json()["binding_id"]
    patched = await env["client"].patch(
        f"{base}/{job_id}", headers=auth, json={"credential_binding_ids": [binding]}
    )
    assert patched.status_code == 200, patched.text
    env["task"] = CronAuthorization(
        job_id, env["aid"], _user_id(env["srv"], "alice"), (binding,), env["srv"].services.cron_repo
    )
    return binding


# --------------------------------------------------------- real tool invocation
async def test_credential_http_tool_invoked_with_session_identity(env: dict) -> None:
    await _mk_template(env, "tool-basic")
    cred = await _mk_credential(
        env, env["alice"], "tool-basic", {"username": "e2e-user", "password": "e2e-pass"}
    )
    await _mk_binding(env, env["alice"], cred, "tools")

    from octop.infra.credentials.tools import build_credential_http_tools

    broker = env["srv"].credential_broker
    (tool,) = build_credential_http_tools(broker)
    assert tool.name == "credential_http"

    # Simulate the agent-session configurable context the tool reads at runtime.
    token = var_child_runnable_config.set(
        {"configurable": {"agent_id": env["aid"], "user": _user_id(env["srv"], "alice")}}
    )
    try:
        args = {"binding_alias": "tools", "method": "GET", "path": "/api/basic"}
        assert str(await tool.ainvoke(args)).startswith("Error:")
        active = cron_authorization.set(env["task"])
        try:
            result = await tool.ainvoke(args)
        finally:
            cron_authorization.reset(active)
    finally:
        var_child_runnable_config.reset(token)
    assert "ok" in str(result).lower(), result
    expected = "Basic " + __import__("base64").b64encode(b"e2e-user:e2e-pass").decode()
    assert env["mock"].auth_of("/api/basic")["authorization"] == expected


async def test_tool_denies_when_identity_has_no_binding(env: dict) -> None:
    await _mk_template(env, "tool-basic2")
    cred = await _mk_credential(
        env, env["alice"], "tool-basic2", {"username": "e2e-user", "password": "e2e-pass"}
    )
    await _mk_binding(env, env["alice"], cred, "tools")

    from octop.infra.credentials.tools import build_credential_http_tools

    (tool,) = build_credential_http_tools(env["srv"].credential_broker)
    # A different agent's session finds no binding for the alias → denied.
    token = var_child_runnable_config.set(
        {"configurable": {"agent_id": "OTHER_AGENT", "user": _user_id(env["srv"], "alice")}}
    )
    try:
        result = await tool.ainvoke(
            {"binding_alias": "tools", "method": "GET", "path": "/api/basic"}
        )
    finally:
        var_child_runnable_config.reset(token)
    assert str(result).startswith("Error:")
    assert env["mock"].count_at("/api/basic") == 0


# ---------------------------------------------------------------- injection
async def test_agent_manager_receives_broker_at_boot(env: dict) -> None:
    # The integration env swaps agents for FakeHarnessAgent stand-ins, so the
    # real config assembly is covered by tests/unit/credentials/test_tool_injection.py;
    # here we assert the server wires the broker into the manager at boot.
    registry = env["srv"].app_runtime.agent_registry
    assert registry._credential_broker is not None
    from octop.infra.credentials.broker import CredentialBroker

    assert isinstance(registry._credential_broker, CredentialBroker)


# --------------------------------------------------------------- oauth2 endpoints
async def test_oauth2_authorize_and_callback_endpoints(env: dict) -> None:
    await _mk_template(
        env,
        "tool-oauth",
        kind="oauth2",
        extra_policy={
            "authorization_url": env["mock"].base_url + "/oauth2/authorize",
            "token_url": env["mock"].base_url + "/oauth2/token",
        },
    )
    cred = await _mk_credential(
        env,
        env["alice"],
        "tool-oauth",
        {"client_id": "cc-oauth-id", "client_secret": "cc-oauth-secret"},
    )
    await _mk_binding(env, env["alice"], cred, "oa")

    # 1. authorize endpoint returns a provider URL bound to state.
    r = await env["client"].post(f"/api/credentials/{cred}/oauth2/authorize", headers=env["alice"])
    assert r.status_code == 200, r.text
    authorize_url = r.json()["authorize_url"]
    assert "/oauth2/authorize?" in authorize_url and "state=" in authorize_url

    # 2. simulate the user approving at the provider: follow the authorize URL.
    async with httpx.AsyncClient(follow_redirects=False) as raw:
        resp = await raw.get(authorize_url)
    assert resp.status_code == 302
    location = resp.headers["location"]

    # 3. hit the callback endpoint with the code/state as the browser would.
    callback_path = location[location.index("/api/credentials/oauth2/callback") :]
    r = await env["client"].get(callback_path, headers=env["alice"])
    assert r.status_code == 303, getattr(r, "text", "")
    assert "/credentials" in r.headers.get("location", "")

    # 4. the credential now carries tokens — the brokered call succeeds.
    from octop.infra.credentials.tools import build_credential_http_tools

    (tool,) = build_credential_http_tools(env["srv"].credential_broker)
    token = var_child_runnable_config.set(
        {"configurable": {"agent_id": env["aid"], "user": _user_id(env["srv"], "alice")}}
    )
    active = cron_authorization.set(env["task"])
    try:
        result = await tool.ainvoke({"binding_alias": "oa", "method": "GET", "path": "/api/bearer"})
    finally:
        cron_authorization.reset(active)
        var_child_runnable_config.reset(token)
    assert "ok" in str(result).lower(), result
    assert env["mock"].auth_of("/api/bearer")["authorization"] == "Bearer oauth-at"


async def test_oauth2_callback_rejects_bad_state(env: dict) -> None:
    r = await env["client"].get(
        "/api/credentials/oauth2/callback?code=x&state=forged", headers=env["alice"]
    )
    assert r.status_code == 403


# ------------------------------------------------------------------ test endpoint
async def test_credential_test_endpoint_runs_guarded(env: dict) -> None:
    await _mk_template(env, "tool-tb")
    cred = await _mk_credential(
        env, env["alice"], "tool-tb", {"username": "e2e-user", "password": "e2e-pass"}
    )
    r = await env["client"].post(f"/api/credentials/{cred}/test", headers=env["alice"])
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == 200 and "ok" in body["result"].lower()
    assert env["mock"].count_at("/api/basic") == 1
