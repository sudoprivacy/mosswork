"""Employee paths through Web into the lightweight Control process."""

import time

import httpx
import pytest

from octop.api.control import build_control_app
from octop.api.enterprise import build_web_app
from octop.infra.auth.tokens import decode_token, session_id
from octop.infra.db.repos.execution import ExecutionConflict
from octop.infra.execution.roles import ControlProcess
from tests.integration.test_control_protocol import signing_key as signing_key
from tests.support.auth import TEST_PASSWORD, auth_header, bearer


@pytest.fixture
async def employee_site(env_admin_alice, monkeypatch):
    _, server, admin, employee = env_admin_alice
    # Normal CI uses SQLite; keep the real role object, repos and HTTP handlers.
    monkeypatch.setattr("octop.infra.execution.roles.require_initialized", lambda db: None)
    monkeypatch.setenv("MOSSWORK_COMPANY_URL", "https://employees.example:8443")
    control = ControlProcess(server.paths.root)
    control._started = True

    def unexpected_worker(request):
        pytest.fail(f"directory/auth contacted a Worker: {request.url.path}")

    try:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(unexpected_worker),
            mounts={"http://control": httpx.ASGITransport(app=build_control_app(control))},
        ) as upstream:
            web = build_web_app(
                server, "http://worker", control_url="http://control", runtime_client=upstream
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=web), base_url="https://employees.example:8443"
            ) as entry:
                yield entry, control, admin, employee
    finally:
        await control.stop()


async def test_public_invitation_and_logout_from_employee_entry(employee_site):
    entry, control, admin, _ = employee_site
    path = "/api/users/invites"
    created = await entry.post(path, json={}, headers=admin)
    assert created.status_code == 201, created.text
    invite = created.json()
    expected = f"https://employees.example:8443/invite?code={invite['code']}"
    assert invite["invite_url"] == expected
    assert invite["public_origin_configured"] is True
    assert (await entry.get(path, headers=admin)).json()[0]["invite_url"] == expected
    issue = await entry.post(path, json={}, headers=admin)
    unused = issue.json()
    revoked = await entry.post(f"{path}/{unused['id']}/revoke", headers=admin)
    assert revoked.json()["invite_url"] == unused["invite_url"]
    register = await entry.post(
        "/api/auth/invite/redeem",
        json={
            "code": invite["code"],
            "username": "new_employee",
            "password": TEST_PASSWORD,
        },
    )
    assert register.status_code == 200, register.text
    token = register.json()["access_token"]
    employee_id = register.json()["user"]["id"]
    credentials = bearer(token)
    other = await auth_header(entry, username="new_employee")
    assert (await entry.get("/api/auth/me", headers=credentials)).status_code == 200
    session = session_id(token, decode_token(control.services.secret_repo.get("jwt"), token))
    now = int(time.time())
    devices = control.services.device_repo
    assert devices.issue_code("pair", employee_id, session, now + 60, now + 120)
    assert devices.pair("pair", "desktop", "device-digest", "Laptop", "macos", 2, now)
    assert devices.issue_code("pending", employee_id, session, now + 60, now + 120)
    identities = control.services.communication_identity_repo
    identities.store_ticket("ticket", employee_id, session, now + 30, now + 120)
    response = await entry.post("/api/auth/logout", headers=credentials)
    assert response.status_code == 204 and response.content == b""
    assert (await entry.get("/api/auth/me", headers=credentials)).status_code == 401
    assert (await entry.get("/api/auth/me", headers=other)).status_code == 200
    assert identities.consume_ticket("ticket") is None
    assert devices.authenticate("device-digest", now) is None
    assert devices.list_for_owner(employee_id)[0]["revoked_at"] is not None
    assert devices.pairing_owner("pending", now) is None
    assert len(control.services.audit_repo.query(actor="new_employee", action="auth.logout")) == 1


async def test_directory_and_task_when_employees_default_worker_is_offline(employee_site):
    entry, control, admin, employee = employee_site
    services = control.services
    owner = services.user_repo.get_by_username("alice").id
    admin_id = services.user_repo.get_by_username("admin").id
    execution = services.execution_repo
    execution.configure_topology({"first": "http://first", "second": "http://second"})
    execution.enable_placements()
    default = execution.worker_for(owner)
    healthy = next(node for node in ("first", "second") if node != default)
    execution.register(healthy, "boot", "worker")
    with pytest.raises(ExecutionConflict, match="executor_fenced"):
        execution.route(owner)
    agents = services.agent_repo
    agents.create(
        agent_id="personal", user_id=owner, name="Mine", creation_executor=(healthy, "boot")
    )
    agents.record_bootstrapped(agents.get("personal").id, True)
    agents.create(
        agent_id="shared",
        user_id=admin_id,
        name="Shared",
        config_json='{"backend":{"type":"host"},"memory":{"backend":{"type":"sqlite","path":"/private"}}}',
    )
    agents.set_shared("shared", True)
    agents.create(agent_id="hidden", user_id=admin_id, name="Private")
    agents.create(agent_id="disabled", user_id=owner, name="Disabled")
    agents.set_enabled("disabled", False)
    assert (await entry.get("/api/agents")).status_code == 401
    listing = await entry.get("/api/agents", headers=employee)
    assert listing.status_code == 200, listing.text
    rows = {row["agent_id"]: row for row in listing.json()}
    assert {"personal", "shared"} <= rows.keys()
    assert not {"hidden", "disabled"} & rows.keys()
    assert rows["personal"]["bootstrap_pending"] is False
    assert rows["shared"]["bootstrap_pending"] is True
    assert rows["shared"]["requires_private_instance"] and rows["personal"]["isolated"]
    assert rows["shared"]["config"]["backend"] == {"type": "docker"}
    assert rows["shared"]["config"]["memory"]["backend"] == {"type": "sqlite"}
    assert rows["personal"]["is_owner"] and not rows["shared"]["is_owner"]
    assert (await entry.get("/api/agents?scope=all", headers=employee)).status_code == 403
    staff = await entry.get(f"/api/agents?scope=all&owner_user_id={owner}", headers=admin)
    assert staff.status_code == 200
    assert all(row["user_id"] == owner for row in staff.json())
    agent = rows["personal"]["agent_id"]
    services.thread_repo.insert(
        thread_id="hello",
        agent_id=agent,
        user_id=owner,
        channel_type="dashboard",
        session_key="hello",
    )
    task = await entry.post(
        "/api/executions",
        headers=employee,
        json={
            "agent_id": agent,
            "thread_id": "hello",
            "request_id": "employee-test",
            "text": "hello",
        },
    )
    assert task.status_code == 202, task.text
    run = execution.claim(healthy, "boot")
    assert (run["run_id"], run["agent_id"], run["node_id"]) == (
        task.json()["run_id"],
        agent,
        healthy,
    )


async def test_role_templates_and_avatar_through_web(employee_site):
    from tests.integration.test_user_roles_api import _PNG

    entry, _, admin, employee = employee_site
    path = "/api/users/roles"
    body = {"user_role_name": "Review", "permissions": []}
    assert (await entry.post(path, headers=employee, json=body)).status_code == 403
    created = await entry.post(path, headers=admin, json=body)
    assert created.status_code == 201, created.text
    role = created.json()["user_role_id"]
    url = f"{path}/{role}"
    assert (await entry.patch(url, headers=admin, json={"user_role_name": "Updated"})).is_success
    upload = await entry.post(
        url + "/avatar", headers=admin, files={"file": ("avatar.png", _PNG, "image/png")}
    )
    assert upload.status_code == 201
    listing = (await entry.get(path, headers=admin)).json()
    avatar = next(r for r in listing if r["user_role_id"] == role)["avatar_url"]
    assert (await entry.get(avatar, headers=admin)).content == _PNG
    assert (await entry.delete(url + "/avatar", headers=admin)).status_code == 204
    assert (await entry.delete(url, headers=admin)).status_code == 204


async def test_team_and_admin_status_use_placed_worker(
    env_admin_alice, monkeypatch, signing_key, tmp_path
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from octop.infra.execution.shards import RuntimeShards
    from tests.unit.agents.test_team_service import _PathWorkspace

    mono, server, admin, employee = env_admin_alice
    owner = server.services.user_repo.get_by_username("alice").id
    repo = server.services.execution_repo
    nodes = {"first": "http://first", "second": "http://second"}
    repo.configure_topology(nodes)
    repo.enable_placements()
    node = next(n for n in nodes if n != repo.worker_for(owner))
    repo.register(node, "boot", "worker")
    shards = RuntimeShards(
        SimpleNamespace(
            execution=SimpleNamespace(
                repo=repo, node=node, incarnation="boot", node_channel=True, lease_lost=False
            )
        )
    )
    monkeypatch.setattr(server, "runtime_shards", shards)
    registry = server.app_runtime.agent_registry
    monkeypatch.setattr(registry, "runtime_shards", shards)

    def workspace(agent):
        shards.assert_agent(owner, agent)
        return _PathWorkspace(tmp_path / agent)

    monkeypatch.setattr(registry.teams, "_workspace_for", workspace)
    monkeypatch.setattr(registry, "reload", AsyncMock())
    monkeypatch.setenv("MOSSWORK_AGENT_ISOLATION", "docker")
    monkeypatch.setenv("MOSSWORK_SANDBOX_IMAGE", "mosswork-test:local")
    monkeypatch.setenv("MOSSWORK_SANDBOX_HOST_DATA_DIR", str(server.paths.root))

    # Workspace backends and the LLM runtime are replaced; placement, grants and CRUD are real.
    async def upload_many(ws, pairs):
        for rel, data in pairs:
            ws.write_text(rel, data.decode())

    monkeypatch.setattr(_PathWorkspace, "aupload_many", upload_many, raising=False)
    monkeypatch.setattr(registry, "_backend_workspace_for_row", lambda row: workspace(row.agent_id))
    monkeypatch.setattr(registry, "_start_agent", AsyncMock(return_value=None))
    agents = server.services.agent_repo
    for name in ("alpha", "beta", "gamma", "team"):
        agents.create(
            agent_id=name,
            user_id=owner,
            name=name,
            kind="team" if name == "team" else "expert",
            creation_executor=(node, "boot"),
        )
    registry.teams.replace_members("team", ["alpha", "beta"])
    monkeypatch.setattr("octop.infra.execution.roles.require_initialized", lambda db: None)
    control = ControlProcess(server.paths.root)
    control._started = True
    try:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda req: pytest.fail(f"wrong node {req.url.host}")),
            mounts={
                "http://control": httpx.ASGITransport(app=build_control_app(control)),
                nodes[node]: httpx.ASGITransport(app=mono._mosswork_app),
            },
        ) as upstream:
            web = build_web_app(
                server, nodes["first"], control_url="http://control", runtime_client=upstream
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=web), base_url="https://site"
            ) as entry:
                path = "/api/teams/team"
                assert (await entry.get("/api/teams/template", headers=employee)).is_success
                assert (await entry.get(path, headers=employee)).json()["member_ids"] == [
                    "alpha",
                    "beta",
                ]
                changed = await entry.patch(
                    path, headers=employee, json={"member_ids": ["gamma", "alpha"]}
                )
                assert changed.status_code == 200, changed.text
                assert (await entry.get("/api/teams", headers=employee)).json()[0][
                    "member_ids"
                ] == ["gamma", "alpha"]
                admin_edit = await entry.patch(
                    path, headers=admin, json={"member_ids": ["beta", "alpha"]}
                )
                assert admin_edit.status_code == 200, admin_edit.text
                admin_id = server.services.user_repo.get_by_username("admin").id
                agents.create(
                    agent_id="admin-private",
                    user_id=admin_id,
                    name="Admin private",
                    creation_executor=(node, "boot"),
                )
                denied = await entry.patch(
                    path, headers=admin, json={"member_ids": ["alpha", "admin-private"]}
                )
                assert (
                    denied.status_code == 400
                    and denied.json()["error"]["code"] == "TEAM_MEMBER_INVALID"
                )
                other = next(n for n in nodes if n != node)
                repo.register(other, "other-boot", "worker")
                agents.create(
                    agent_id="remote",
                    user_id=owner,
                    name="Remote",
                    creation_executor=(other, "other-boot"),
                )
                for rejected in (
                    await entry.post(
                        "/api/teams",
                        headers=employee,
                        json={"name": "mixed", "member_ids": ["alpha", "remote"]},
                    ),
                    await entry.patch(path, headers=admin, json={"member_ids": ["beta", "remote"]}),
                ):
                    assert rejected.status_code == 409, rejected.text
                    assert rejected.json()["error"]["code"] == "TEAM_MEMBER_PLACEMENT"
                created = await entry.post(
                    "/api/teams",
                    headers=employee,
                    json={"name": "same worker", "member_ids": ["alpha", "beta"]},
                )
                assert created.status_code == 200, created.text
                assert created.json()["member_ids"] == ["alpha", "beta"]
                assert repo.route_agent(owner, created.json()["team_id"]) == nodes[node]
                result = await entry.get("/api/agents/alpha/status", headers=admin)
                assert result.status_code == 200, result.text
                assert (
                    await entry.get("/api/agents/main/status", headers=employee)
                ).status_code in (403, 404)
                assert (await entry.delete(path, headers=employee)).status_code == 204
    finally:
        await control.stop()


async def test_invited_employees_receive_one_default_when_a_worker_joins(
    employee_site, env_admin_alice, monkeypatch
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from octop.infra.execution.shards import RuntimeShards

    entry, control, admin, _ = employee_site
    _, server, _, _ = env_admin_alice
    services = server.services
    repo = services.execution_repo
    repo.configure_topology({"offline": "http://offline", "available": "http://available"})
    repo.enable_placements()

    async def signup(username):
        invite = (await entry.post("/api/users/invites", json={}, headers=admin)).json()
        signed = await entry.post(
            "/api/auth/invite/redeem",
            json={"code": invite["code"], "username": username, "password": TEST_PASSWORD},
        )
        assert signed.status_code == 200, signed.text
        return signed.json()["user"]["id"]

    first, assigned = await signup("onboard"), await signup("assigned")
    assert not services.agent_repo.list_by_user(first)
    with services.db.transaction() as conn:
        conn.execute("UPDATE users SET expert_access_mode='assigned_only' WHERE id=?", (assigned,))
    repo.register("available", "boot", "worker")
    worker = SimpleNamespace(
        services=services,
        app_runtime=server.app_runtime,
        expert_catalog=server.expert_catalog,
        execution=SimpleNamespace(
            repo=repo,
            node="available",
            incarnation="boot",
            node_channel=True,
            io=server.management_io,
        ),
    )
    shards = RuntimeShards(worker)
    registry = server.app_runtime.agent_registry
    monkeypatch.setattr(registry, "runtime_shards", shards)
    monkeypatch.setattr(registry, "_seed_expert_template", AsyncMock())
    monkeypatch.setattr(registry, "_complete_create_bootstrap", AsyncMock())
    for _ in range(3):
        await shards.bootstrap_invited_expert()
    (only,) = services.agent_repo.list_by_user(first)
    assert only.template_name == "general-assistant"
    assert repo.route_agent(first, only.agent_id) == "http://available"
    assert not services.agent_repo.list_by_user(assigned)
    with services.db.connect() as conn:
        assert not conn.execute(
            "SELECT key FROM settings WHERE key LIKE 'invite.default.%'"
        ).fetchall()
