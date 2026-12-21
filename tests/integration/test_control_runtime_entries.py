import json
from contextlib import asynccontextmanager
from copy import copy
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from moss_gateway.models import InboundMessage

from octop.api.common.runtime_routing import creates_agent, grant_agent
from octop.api.control import build_control_app
from octop.api.enterprise import build_web_app
from octop.api.middleware.runtime_activity import RuntimeActivityMiddleware
from octop.infra.agents.manager import AgentCreateSpec
from octop.infra.db.repos.execution import ExecutionConflict
from octop.infra.execution.gateway import GatewayExecution
from octop.infra.execution.runtime_grants import GRANT_HEADER
from octop.infra.execution.service import ExecutionService
from octop.infra.execution.shards import RuntimeShards
from tests.integration.test_control_protocol import signing_key as signing_key
from tests.support.auth import create_user
from tests.support.http import chat_ws_path, ws_connect
from tests.unit.agents.test_private_instance import workspace

_CREATION_PATHS = (
    "/api/agents",
    "/api/teams",
    "/api/agents/from-expert/default",
    "/api/experts/published/sample/install",
    "/api/experts/hub/sample/install",
    "/api/experts/market/sample/install",
)


@pytest.mark.parametrize("path", _CREATION_PATHS)
def test_creation_paths_do_not_identify_an_existing_agent(path):
    assert creates_agent("POST", path)
    assert grant_agent("POST", path, {"agent_id": "untrusted"}) is None


@pytest.mark.parametrize(
    "path,expected",
    [
        ("/api/agents/local/chat/ws", "local"),
        ("/api/agents/local/terminal/ws", "local"),
        ("/api/browser-stream/ws", None),
        ("/api/mobile-stream/ws", None),
        ("/api/mobile/adb/shell/ws", None),
        ("/api/desktop-stream/ws", None),
        ("/api/im/realtime", None),
        ("/api/agents/source/private-instance", None),
    ],
)
def test_websocket_scope_is_derived_from_real_endpoint(path, expected):
    assert grant_agent("WEBSOCKET", path, {"agent_id": "untrusted"}) == expected


async def test_web_obtains_grant_before_forwarding_and_preserves_existing_request(env):
    _, server, auth = env
    calls = []
    status = 200
    path = "/api/agents/main/workspace/file"

    async def upstream(request):
        calls.append(request)
        if request.url.host == "control":
            assert request.url.path == "/_cluster/runtime-grant"
            assert request.headers["authorization"] == auth["Authorization"]
            assert GRANT_HEADER not in request.headers
            assert json.loads(request.content) == {
                "agent_id": "main",
                "path": path,
                "method": "PUT",
            }
            return httpx.Response(
                status, json={"token": "issued", "origin": "https://selected", "expires_at": 1}
            )
        assert request.url.host == "selected"
        assert request.headers.get_list(GRANT_HEADER) == ["issued"]
        assert request.url.query == b"path=example.txt"
        assert request.content == b"content"
        return httpx.Response(200, stream=httpx.ByteStream(b"ok"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as transport:
        app = build_web_app(
            server, "https://fallback", control_url="https://control", runtime_client=transport
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://web"
        ) as web:
            headers = {**auth, GRANT_HEADER: "external"}
            response = await web.put(
                path + "?path=example.txt", headers=headers, content=b"content"
            )
            assert response.status_code == 200 and response.text == "ok"
            status = 403
            assert (await web.put(path, headers=headers)).status_code == 403
            assert (await web.post("/_cluster/runtime-grant", headers=headers)).status_code == 404
            assert [request.url.host for request in calls] == ["control", "selected", "control"]


async def test_worker_rejects_missing_ticket_before_entering_original_handler(env):
    _, server, auth = env
    shards = SimpleNamespace(
        service=SimpleNamespace(node_channel=object()), node="worker", incarnation="boot"
    )
    entered = AsyncMock()
    worker_server = copy(server)
    worker_server.runtime_shards = shards
    worker = RuntimeActivityMiddleware(entered, server=worker_server)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=worker), base_url="http://worker"
    ) as direct:
        response = await direct.get("/api/agents/main/workspace/file", headers=auth)
        assert response.status_code == 403
        assert (await direct.get("/api/users/page", headers=auth)).status_code == 404
    entered.assert_not_awaited()


async def test_existing_dashboard_ws_forwards_original_token_and_control_grant(env, monkeypatch):
    _, server, auth = env
    path = "/api/agents/main/chat/ws"
    raw = auth["Authorization"].removeprefix("Bearer ")
    received = []

    async def upstream(request):
        assert request.url.host == "control"
        assert request.headers["authorization"] == auth["Authorization"]
        assert json.loads(request.content) == {
            "agent_id": "main",
            "path": path,
            "method": "WEBSOCKET",
        }
        return httpx.Response(
            200, json={"origin": "https://chosen", "token": "signed", "expires_at": 1}
        )

    @asynccontextmanager
    async def connect(target, *, additional_headers, **kwargs):
        assert target == f"wss://chosen{path}?token={raw}"
        assert [
            value for key, value in additional_headers if key.lower() == GRANT_HEADER.lower()
        ] == ["signed"]
        received.append(target)
        raise OSError("simulated socket shutdown")
        yield

    monkeypatch.setattr("websockets.asyncio.client.connect", connect)
    scope = {
        "type": "websocket",
        "scheme": "ws",
        "path": path,
        "root_path": "",
        "query_string": f"token={raw}".encode(),
        "headers": [(GRANT_HEADER.lower().encode(), b"external")],
        "server": ("web", 80),
    }
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as transport:
        app = build_web_app(
            server, "https://fallback", control_url="https://control", runtime_client=transport
        )
        receive = AsyncMock(
            side_effect=[
                {"type": "websocket.connect"},
                {
                    "type": "websocket.receive",
                    "text": json.dumps(
                        {
                            "type": "user_turn",
                            "text": "tools",
                            "thread_id": "thread",
                            "client_request_id": "id",
                            "skills": ["tool"],
                        }
                    ),
                },
            ]
        )
        await app(scope, receive, AsyncMock())
    assert len(received) == 1


@pytest.mark.parametrize("employee", [False, True], ids=["admin", "employee"])
async def test_existing_create_binds_selected_node_before_seeding(env, monkeypatch, employee):
    client, server, admin = env
    headers = (
        await create_user(client, admin, username="creator", permissions=["experts"])
        if employee
        else admin
    )
    owner = server.services.user_repo.get_by_username("creator" if employee else "admin").id
    repo = server.services.execution_repo
    nodes = {"first": "https://first", "second": "https://second"}
    repo.configure_topology(nodes)
    repo.enable_placements()
    repo.register("second", "boot", "worker")
    assert repo.route_creation(owner) == nodes["second"]
    registry = server.app_runtime.agent_registry
    shards = SimpleNamespace(
        node="second",
        incarnation="boot",
        service=SimpleNamespace(node_channel=True),
        repo=repo,
        workers=nodes,
    )
    monkeypatch.setattr(registry, "runtime_shards", shards)
    monkeypatch.setenv("MOSSWORK_AGENT_ISOLATION", "docker")
    started = []

    async def start(row, **kwargs):
        assert repo.runtime_grant(owner, row.agent_id)["node_id"] == "second"
        assert (server.paths.agents_dir / row.agent_id).is_dir()
        started.append(row.agent_id)

    monkeypatch.setattr(registry, "_start_agent", start)

    async def selected(request):
        assert request.url.host == "second"
        response = await client.post(
            request.url.path, headers=request.headers, content=request.content
        )
        return httpx.Response(response.status_code, stream=httpx.ByteStream(response.content))

    async with httpx.AsyncClient(transport=httpx.MockTransport(selected)) as transport:
        app = build_web_app(
            server, nodes["first"], control_url="https://control", runtime_client=transport
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://web"
        ) as web:
            response = await web.post("/api/agents", headers=headers, json={"name": "placed"})
    assert response.status_code == 201, response.text
    assert started == [response.json()["agent_id"]]


async def test_placement_refusal_precedes_workspace_creation(env, monkeypatch):
    _, server, _ = env
    manager = server.app_runtime.agent_registry
    place = Mock(side_effect=ExecutionConflict("runtime_owner_mismatch"))
    shards = SimpleNamespace(
        service=SimpleNamespace(node_channel=object()), node="worker", incarnation="boot"
    )
    monkeypatch.setattr(manager, "runtime_shards", shards)
    monkeypatch.setenv("MOSSWORK_AGENT_ISOLATION", "docker")
    monkeypatch.setattr(manager._repos.agent_repo, "create", place)
    with pytest.raises(ExecutionConflict, match="runtime_owner_mismatch"):
        await manager.create(AgentCreateSpec(user_id=1, name="Placement", agent_id="PLACE123"))
    assert place.call_args.kwargs["creation_executor"] == ("worker", "boot")
    assert not (server.paths.agents_dir / "PLACE123").exists()
    assert server.services.agent_repo.get("PLACE123") is None


async def test_fenced_create_rolls_back_insert_and_preserves_existing_volume(env, monkeypatch):
    _, server, _ = env
    repo = server.services.execution_repo
    repo.configure_topology({"worker": "https://worker"})
    repo.enable_placements()
    repo.register("worker", "current", "worker")
    manager = server.app_runtime.agent_registry
    shards = SimpleNamespace(
        service=SimpleNamespace(node_channel=True), node="worker", incarnation="stale"
    )
    monkeypatch.setattr(manager, "runtime_shards", shards)
    monkeypatch.setenv("MOSSWORK_AGENT_ISOLATION", "docker")
    old_volume = server.paths.agents_dir / "PLACE123"
    old_volume.mkdir(parents=True)
    (old_volume / "marker").write_bytes(b"existing")
    with pytest.raises(ExecutionConflict):
        await manager.create(AgentCreateSpec(user_id=1, name="Rejected", agent_id="PLACE123"))
    assert server.services.agent_repo.get("PLACE123") is None
    assert (old_volume / "marker").read_bytes() == b"existing"


async def test_refresh_published_expert_routes_to_source_and_denies_peer(env_admin_alice):
    _, server, admin, peer = env_admin_alice
    services = server.services
    owner = services.user_repo.get_by_username("admin").id
    repo = services.execution_repo
    nodes = {"first": "https://first", "second": "https://second"}
    repo.configure_topology(nodes)
    repo.enable_placements()
    for node in nodes:
        repo.register(node, "boot", "worker", capacity=4, sandbox_slots=4)
    services.agent_repo.create(
        agent_id="source", user_id=owner, name="Source", creation_executor=("second", "boot")
    )
    services.published_expert_repo.create(
        id="published",
        slug="published",
        name="Published",
        created_by=str(owner),
        source_agent_id="source",
    )
    routed = []

    async def upstream(request):
        routed.append(request.url.host)
        return httpx.Response(200, stream=httpx.ByteStream(b"{}"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as transport:
        app = build_web_app(
            server, nodes["first"], control_url="https://control", runtime_client=transport
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://web"
        ) as web:
            path = "/api/experts/published/published/refresh"
            assert (await web.post(path, headers=peer)).status_code == 403
            assert (await web.post(path, headers=admin)).status_code == 200
    assert routed == ["second"]


async def test_shared_copy_uses_source_placement_and_reuses_employee_instance(
    env, monkeypatch, tmp_path
):
    client, server, admin = env
    employee = await create_user(client, admin, username="viewer", permissions=[])
    users = server.services.user_repo
    viewer = users.get_by_username("viewer").id
    owner = users.get_by_username("admin").id
    repo = server.services.execution_repo
    nodes = {"first": "https://first", "second": "https://second"}
    repo.configure_topology(nodes)
    repo.enable_placements()
    for node in nodes:
        repo.register(node, "boot", "worker", capacity=4, sandbox_slots=4)
    source = "sharedcopy"
    employee_node = repo.worker_for(viewer)
    source_node = next(node for node in nodes if node != employee_node)
    server.services.agent_repo.create(
        agent_id=source,
        user_id=owner,
        name="Shared source",
        creation_executor=(source_node, "boot"),
    )
    server.services.agent_repo.set_shared(source, True)
    original = workspace(tmp_path / source)
    await original.aupload_many([("SOUL.md", b"shared definition"), ("USER.md", b"owner only")])
    registry = server.app_runtime.agent_registry
    monkeypatch.setattr(
        registry, "workspace_for_agent", lambda agent: original if agent == source else None
    )
    monkeypatch.setattr(
        registry, "_backend_workspace_for_row", lambda row: workspace(tmp_path / row.agent_id)
    )
    monkeypatch.setattr(registry, "_start_agent", AsyncMock(return_value=None))
    routed = []

    async def upstream(request):
        node = request.url.host
        routed.append(node)
        service = ExecutionService(repo, node=node, incarnation="boot", role="worker")
        service.node_channel = AsyncMock()
        monkeypatch.setattr(server, "execution", service)
        shards = RuntimeShards(server)
        monkeypatch.setattr(server, "runtime_shards", shards)
        monkeypatch.setattr(registry, "runtime_shards", shards)
        response = await client.post(request.url.path, headers=request.headers)
        return httpx.Response(response.status_code, stream=httpx.ByteStream(response.content))

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as transport:
        app = build_web_app(
            server, nodes[employee_node], control_url="https://control", runtime_client=transport
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://web"
        ) as web:
            path = f"/api/agents/{source}/private-instance"
            first = await web.post(path, headers=employee)
            first.raise_for_status()
            clone = first.json()["agent_id"]
            again = await web.post(path, headers=employee)
            assert again.json() == {"agent_id": clone}
    assert routed == [source_node, employee_node]
    assert repo.runtime_grant(viewer, clone)["node_id"] == source_node
    assert await workspace(tmp_path / clone).aread_text("SOUL.md") == "shared definition"
    assert await workspace(tmp_path / clone).aread_text("USER.md") is None


async def test_employee_creation_and_delegated_admin_boundaries(env):
    client, server, admin = env
    employee = await create_user(client, admin, username="limited", permissions=["users"])
    for path in _CREATION_PATHS:
        denied = await client.post(path, headers=employee, json={"name": "blocked"})
        assert denied.status_code == 403, path
        assert denied.json()["error"]["details"]["permission"] == "experts", path
    owner = server.services.user_repo.get_by_username("admin").id
    response = await client.post(
        f"/api/users/{owner}/reset-password",
        headers=employee,
        json={"new_password": "ExamplePassword891"},
    )
    assert response.status_code == 403


async def test_web_timezone_uses_control_when_workers_are_offline(env_admin_alice):
    _, server, admin, employee = env_admin_alice
    control = copy(server)
    control.services = replace(
        server.services, config=replace(server.services.config, default_timezone="Pacific/Auckland")
    )

    def offline(request):
        raise httpx.ConnectError("worker offline", request=request)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(offline),
        mounts={"https://control": httpx.ASGITransport(app=build_control_app(control))},
    ) as upstream:
        app = build_web_app(
            server, "https://worker", control_url="https://control", runtime_client=upstream
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://web"
        ) as web:
            for headers in (admin, employee):
                response = await web.get("/api/settings/timezone", headers=headers)
                assert response.status_code == 200, response.text
                assert response.json() == {"timezone": "Pacific/Auckland"}
            assert (await web.get("/api/settings/timezone")).status_code == 401
            assert (await web.get("/api/settings/upload", headers=admin)).status_code == 200
            assert (await web.get("/api/settings/hitl", headers=admin)).status_code == 503
            provider = await web.post(
                "/api/admin/providers", headers=admin, json={"name": "offsite", "kind": "openai"}
            )
            assert provider.status_code == 201, provider.text
            assert (
                await web.put(
                    "/api/providers/active-model",
                    headers=admin,
                    json={"provider_name": "offsite", "model": "test"},
                )
            ).status_code == 200
            assert (await web.get("/api/providers", headers=admin)).status_code == 200


async def test_web_employee_form_loads_roles_and_creates_through_control(env):
    _, server, admin = env
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=build_control_app(server))
    ) as upstream:
        app = build_web_app(
            server, "https://worker", control_url="https://control", runtime_client=upstream
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://web"
        ) as web:
            catalog = await web.get("/api/users/roles", headers=admin)
            catalog.raise_for_status()
            role = next(
                row["user_role_id"] for row in catalog.json() if row["system_role"] != "admin"
            )
            created = await web.post(
                "/api/users",
                headers=admin,
                json={
                    "username": "form-employee",
                    "password": "ExamplePassword891",
                    "role": role,
                    "permissions": ["experts"],
                },
            )
            assert created.status_code == 201, created.text
            row = server.services.user_repo.get_by_username("form-employee")
            assert row.id == created.json()["id"] and row.permissions == ["experts"]


async def test_original_ws_turn_reaches_worker_claim_and_returns_one_receipt(
    env, signing_key, monkeypatch
):
    client, server, headers = env
    owner = server.services.user_repo.get_by_username("admin").id
    repo = server.services.execution_repo
    repo.configure_topology({"worker": "https://worker"})
    repo.enable_placements()
    repo.register("worker", "boot", "worker")
    agent = "wsinstance"
    server.services.agent_repo.create(
        agent_id=agent, user_id=owner, name="WS expert", creation_executor=("worker", "boot")
    )
    thread = "ws-thread"
    server.services.thread_repo.insert(
        thread_id=thread,
        agent_id=agent,
        user_id=owner,
        channel_type="dashboard",
        session_key=thread,
    )
    service = ExecutionService(repo, node="worker", incarnation="boot", role="worker")
    service.node_channel = AsyncMock()
    monkeypatch.setattr(server, "execution", service)
    monkeypatch.setattr(server, "runtime_shards", RuntimeShards(server))
    monkeypatch.setattr(
        server.app_runtime.gateway.processor, "execution", GatewayExecution(server, service)
    )
    path = f"/api/agents/{agent}/chat/ws"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=build_control_app(server)), base_url="https://control"
    ) as control:
        response = await control.post(
            "/_cluster/runtime-grant",
            headers=headers,
            json={"agent_id": agent, "path": path, "method": "WEBSOCKET"},
        )
        response.raise_for_status()
        grant = response.json()["token"]

    async def worker(scope, receive, send):
        scope["headers"].append((GRANT_HEADER.lower().encode(), grant.encode()))
        await client._mosswork_app(scope, receive, send)

    async with ws_connect(worker, chat_ws_path(agent, headers)) as socket:
        await socket.send_json(
            {
                "type": "user_turn",
                "text": "hello",
                "thread_id": thread,
                "client_request_id": "client-request",
            }
        )
        accepted = await socket.receive_json()
        assert accepted["state"] == "queued"
        run = repo.claim("worker", "boot")
        assert (run["run_id"], run["request_key"], run["agent_id"], run["user_id"]) == (
            accepted["execution_id"],
            "client-request",
            agent,
            owner,
        )
        assert (
            InboundMessage.model_validate(json.loads(run["request_json"])["message"]).text
            == "hello"
        )
        fence = (run["run_id"], "worker", "boot", run["token"])
        repo.append(
            *fence, key="response", payload={"frames": [{"type": "token", "content": "reply"}]}
        )
        repo.transition(*fence, "completed", final_frames=[{"type": "done"}])
        frames = await socket.drain_turn()
        assert [frame.get("content") for frame in frames if frame["type"] == "token"] == ["reply"]
        assert frames[-1]["type"] == "done"
        assert not any(frame.get("state") == "queued" for frame in frames)
    assert len(repo.list_runs(state="completed")) == 1
