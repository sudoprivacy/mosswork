import asyncio
import hashlib
import json
import secrets
import time
from contextlib import nullcontext
from copy import copy
from types import SimpleNamespace

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI, Request

from octop.api.control import build_control_app
from octop.api.enterprise import build_web_app
from octop.api.middleware.runtime_activity import RuntimeActivityMiddleware
from octop.infra.db.repos.execution import ExecutionConflict
from octop.infra.errors import MossworkError
from octop.infra.execution.node_channel import NodeChannel
from octop.infra.execution.runtime_grants import GRANT_HEADER, verify_runtime_grant
from octop.infra.execution.service import ExecutionService, public_frames


@pytest.fixture
async def control(env):
    _, server, headers = env
    repo = server.services.execution_repo
    owner = server.services.user_repo.get_by_username("admin").id
    repo.configure_topology({"worker": "https://worker.test"})
    repo.enable_placements()
    server.services.agent_repo.create(agent_id="instance", user_id=owner, name="Expert")
    server.services.thread_repo.insert(
        thread_id="thread",
        agent_id="instance",
        user_id=owner,
        channel_type="dashboard",
        session_key="thread",
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=build_control_app(server)), base_url="http://control"
    ) as client:
        yield client, server, headers, owner


@pytest.fixture
def signing_key(tmp_path, monkeypatch):
    key = Ed25519PrivateKey.generate()
    private = tmp_path / "private.pem"
    private.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    public = tmp_path / "public.pem"
    public.write_bytes(
        key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    )
    monkeypatch.setenv("MOSSWORK_RUNTIME_GRANT_PRIVATE_KEY_FILE", str(private))
    monkeypatch.setenv("MOSSWORK_RUNTIME_GRANT_PUBLIC_KEY_FILE", str(public))
    return key


async def test_runtime_grant_admission_and_current_placement(control, signing_key, monkeypatch):
    client, server, headers, owner = control
    repo = server.services.execution_repo
    repo.register("worker", "boot", "worker")
    path = "/api/agents/instance/chat/ws"
    body = {"agent_id": "instance", "path": path, "method": "WEBSOCKET"}
    endpoint = "/_cluster/runtime-grant"
    assert (await client.post(endpoint, json=body)).status_code == 401
    for invalid in ("/api/agents/other/chat/ws", "/api/auth/login", path + "?token=leak"):
        assert (
            await client.post(endpoint, json={**body, "path": invalid}, headers=headers)
        ).status_code == 403
    response = await client.post(endpoint, json=body, headers=headers)
    assert response.status_code == 200, response.text
    grant = response.json()
    assert grant["origin"] == "https://worker.test"
    assert response.headers["cache-control"] == "no-store"
    expected = {
        "user": owner,
        "agent": "instance",
        "node": "worker",
        "incarnation": "boot",
        "path": path,
        "method": "WEBSOCKET",
    }
    await verify_runtime_grant(server, grant["token"], **expected)
    for field, value in {
        "user": owner + 1,
        "agent": "other",
        "node": "other",
        "incarnation": "old",
        "path": "/api/agents/instance/terminal/ws",
        "method": "POST",
    }.items():
        with pytest.raises(MossworkError):
            await verify_runtime_grant(server, grant["token"], **{**expected, field: value})
    claims = jwt.decode(
        grant["token"], signing_key.public_key(), algorithms=["EdDSA"], audience="mosswork-runtime"
    )
    now = int(time.time())
    await verify_runtime_grant(
        server,
        jwt.encode({**claims, "iat": now + 1, "exp": now + 31}, signing_key, algorithm="EdDSA"),
        **expected,
    )
    for changed in (
        {"iat": now + 5, "exp": now + 35},
        {"iat": now - 30, "exp": now},
        {"instance_id": claims["instance_id"] + 1},
        {"version": 2},
        {"iat": int(time.time()) - 50, "exp": int(time.time()) - 20},
        {"exp": int(time.time()) + 600},
        {"aud": "access"},
    ):
        with pytest.raises(MossworkError):
            await verify_runtime_grant(
                server,
                jwt.encode({**claims, **changed}, signing_key, algorithm="EdDSA"),
                **expected,
            )
    with pytest.raises(MossworkError):
        await verify_runtime_grant(
            server, jwt.encode(claims, Ed25519PrivateKey.generate(), algorithm="EdDSA"), **expected
        )
    with server.services.db.transaction() as connection:
        connection.execute(
            "UPDATE execution_placements SET version=version+1 WHERE agent_id=?", ("instance",)
        )
    with pytest.raises(MossworkError):
        await verify_runtime_grant(server, grant["token"], **expected)
    other = server.services.user_repo.create(username="other-owner", role="user")
    server.services.agent_repo.create(agent_id="theirs", user_id=other, name="Other")
    monkeypatch.setattr(
        repo, "runtime_grant", lambda *_: pytest.fail("cross-owner placement lookup")
    )
    assert (
        await client.post(
            endpoint,
            json={**body, "agent_id": "theirs", "path": "/api/agents/theirs/chat/ws"},
            headers=headers,
        )
    ).status_code == 404


@pytest.fixture
def node_token(monkeypatch, tmp_path):
    token = secrets.token_urlsafe(36)
    secret = tmp_path / "node-token"
    secret.write_text(token)
    registry = tmp_path / "registry.json"
    registry.write_text(json.dumps({"worker": hashlib.sha256(token.encode()).hexdigest()}))
    monkeypatch.setenv("MOSSWORK_NODE_TOKEN_FILE", str(secret))
    monkeypatch.setenv("MOSSWORK_NODE_REGISTRY_FILE", str(registry))
    return secret


async def test_node_channel_and_idempotent_task_receipts(control, monkeypatch, node_token):
    client, server, headers, owner = control
    repo = server.services.execution_repo
    pool_creations = []

    def pooled_client(**kwargs):
        pool_creations.append(kwargs)
        return client

    monkeypatch.setattr("octop.infra.execution.node_channel.httpx.AsyncClient", pooled_client)
    channel = NodeChannel("https://control", "worker", "boot")
    assert (
        await channel.request("register", container_id="container", capacity=3, sandbox_slots=2)
    )["ok"]
    await channel.request("heartbeat")
    body = {"agent_id": "instance", "thread_id": "thread", "request_id": "request", "text": "hello"}
    first, second = await asyncio.gather(
        *(client.post("/api/executions", headers=headers, json=body) for _ in range(2))
    )
    assert first.status_code == second.status_code == 202, first.text
    assert first.json() == second.json()
    receipt = first.json()
    assert receipt == {
        "run_id": receipt["run_id"],
        "request_id": "request",
        "agent_id": "instance",
        "thread_id": "thread",
        "state": "queued",
        "event_seq": 1,
    }
    assert first.headers["location"] == "/api/executions/" + receipt["run_id"]
    assert (
        await client.post("/api/executions", json={**body, "text": "changed"}, headers=headers)
    ).status_code == 409
    run = await channel.request("claim")
    fence = {"run_id": run["run_id"], "token": run["token"]}
    assert run["run_id"] == receipt["run_id"]
    assert await channel.request("claim") is None
    assert (await channel.request("check", **fence))["ok"]
    event = {
        "key": "batch",
        "payload": {"type": "execution.frames", "frames": [{"type": "token", "content": "ok"}]},
    }
    seq = await channel.request("event", **fence, **event)
    assert seq == await channel.request("event", **fence, **event)
    repo.command(run["run_id"], user=owner, key="stop", kind="cancel", payload={})
    assert (await channel.request("commands", **fence))[0]["command_key"] == "stop"
    assert (await channel.request("state", **fence))["state"] == "cancel_requested"
    await channel.request("applied", **fence, key="stop")
    committed = await channel.request("transition", **fence, state="cancelled")
    assert committed == await channel.request("transition", **fence, state="cancelled")
    with pytest.raises(ExecutionConflict, match="event_identity_conflict"):
        await channel.request(
            "transition", **fence, state="cancelled", final_frames=[{"type": "done"}]
        )
    replay = await client.post("/api/executions", json=body, headers=headers)
    assert replay.json()["state"] == "cancelled"
    assert replay.json()["event_seq"] > seq
    node_token.write_text(secrets.token_urlsafe(36))
    with pytest.raises(ExecutionConflict, match="executor_fenced"):
        await channel.request("heartbeat")
    assert len(pool_creations) == 1
    await channel.close()
    assert client.is_closed


async def test_remote_worker_command_failure_replays_through_control(
    control, monkeypatch, node_token
):
    client, server, headers, owner = control
    repo = server.services.execution_repo
    channel = NodeChannel("https://control", "worker", "boot")
    monkeypatch.setattr(channel, "_client", client)
    await channel.request("register", capacity=1, sandbox_slots=1, container_id="container")
    body = {
        "agent_id": "instance",
        "thread_id": "thread",
        "request_id": "remote-error",
        "text": "hi",
    }
    response = await client.post("/api/executions", headers=headers, json=body)
    assert response.status_code == 202, response.text
    run = await channel.request("claim", guarded_claim=True)

    async def handler(run, decision):
        await asyncio.Event().wait()
        yield {}

    async def fail_commands(active):
        raise TimeoutError("private command reader detail")

    service = ExecutionService(repo, node="worker", incarnation="boot", role="worker")
    service.node_channel = channel
    service.handler = handler
    monkeypatch.setattr(service, "_commands", fail_commands)
    monkeypatch.setattr(
        service.io, "run", lambda *_a, **_kw: pytest.fail("unexpected local DB access")
    )
    await asyncio.wait_for(service._execute(run), 5)
    event = repo.events(run["run_id"], user=owner)[-1]
    assert event["payload"]["state"] == "unknown"
    assert event["payload"]["failure"] == {
        "request_id": "remote-error",
        "reason": "stream_errors.service_timeout",
    }
    frames = public_frames(event, run=run["run_id"], thread="thread", locale="zh")
    error = next(frame for frame in frames if frame["type"] == "error")
    assert error["request_id"] == "remote-error"
    assert "private command reader detail" not in error["message"]


async def test_control_records_approval_and_inspects_unresolved_operations(control):
    client, server, headers, owner = control
    repo = server.services.execution_repo
    repo.register("worker", "boot", "worker", capacity=2, sandbox_slots=3)
    repo.submit(
        user=owner,
        agent="instance",
        thread="thread",
        operation="chat",
        key="approve-me",
        request={},
    )
    run = repo.claim("worker", "boot")
    repo.transition(
        run["run_id"],
        "worker",
        "boot",
        run["token"],
        "awaiting_approval",
        approval_id="approval-id",
    )
    path = "/api/executions/" + run["run_id"] + "/approval"
    body = {
        "request_id": "decision",
        "approval_id": "approval-id",
        "decisions": [{"type": "reject"}],
    }
    assert (await client.post(path, headers=headers, json=body)).status_code == 202
    assert (await client.post(path, headers=headers, json=body)).status_code == 202
    assert (
        await client.post(path, headers=headers, json={**body, "decisions": [{"type": "approve"}]})
    ).status_code == 409
    overview = (await client.get("/api/admin/execution-nodes", headers=headers)).json()["nodes"]
    assert next(node for node in overview if node["node_id"] == "worker")["workspace_count"] == 1
    review = "/api/admin/execution-nodes/worker/review"
    assert (await client.get(review, headers=headers)).json()["runs"][0]["run_id"] == run["run_id"]
    assert (await client.get(review + "/" + run["run_id"], headers=headers)).json()["run"][
        "state"
    ] == "awaiting_approval"


async def test_legacy_submission_receipt(control):
    client, server, headers, owner = control
    repo = server.services.execution_repo
    repo.register("worker", "boot", "worker")
    turn = {"thread_id": "thread", "messages": [{"role": "user", "content": "hello"}]}
    run = repo.submit(
        user=owner,
        agent="instance",
        thread="thread",
        operation="chat",
        key="old",
        request={"mode": "harness", "request": turn, "message_indices": []},
    )
    body = {"agent_id": "instance", "thread_id": "thread", "request_id": "old", "text": "hello"}
    response = await client.post("/api/executions", headers=headers, json=body)
    assert response.status_code == 202
    assert response.json()["run_id"] == run["run_id"]
    assert (
        await client.post("/api/executions", headers=headers, json={**body, "text": "different"})
    ).status_code == 409


async def test_web_control_worker_http_grant(control, signing_key):
    _, server, headers, _ = control
    repo = server.services.execution_repo
    repo.register("worker", "boot", "worker")
    shards = SimpleNamespace(
        node="worker",
        incarnation="boot",
        service=SimpleNamespace(node_channel=True),
        activity=lambda *_: nullcontext(),
    )
    worker_server = copy(server)
    worker_server.runtime_shards = shards
    worker = FastAPI()
    worker.add_middleware(RuntimeActivityMiddleware, server=worker_server)
    path = "/api/agents/instance/workspace/read"

    @worker.get(path)
    async def read(request: Request):
        assert request.headers[GRANT_HEADER] != "caller-provided"
        return {"accepted": True}

    worker_transport = httpx.ASGITransport(app=worker)
    mounts = {
        "https://worker.test": worker_transport,
        "https://control.test": httpx.ASGITransport(app=build_control_app(server)),
    }
    async with httpx.AsyncClient(mounts=mounts) as transport:
        web = build_web_app(
            server,
            "https://unused.test",
            runtime_client=transport,
            control_url="https://control.test",
        )
        supplied = {**headers, GRANT_HEADER: "caller-provided"}
        direct = await transport.get("https://worker.test" + path, headers=supplied)
        assert direct.status_code == 403
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=web), base_url="https://web.test"
        ) as edge:
            actual = await edge.get(path, headers=supplied)
            assert actual.status_code == 200, actual.text
            assert actual.json() == {"accepted": True}
            shards.incarnation = "replacement"
            stale = await edge.get(path, headers=headers)
            assert stale.status_code == 403
