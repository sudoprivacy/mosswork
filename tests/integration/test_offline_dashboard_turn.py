import json
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from langchain_core.messages import AIMessage, HumanMessage
from starlette.websockets import WebSocketDisconnect

from octop.api.control import build_control_app
from octop.api.enterprise import build_web_app
from octop.api.routers.chat.durable import is_text_turn
from octop.infra.execution.gateway import GatewayExecution
from octop.infra.execution.roles import ControlProcess
from octop.infra.execution.service import ExecutionConflict, ExecutionService
from octop.infra.history.projection import message_input
from tests.support.auth import auth_header, create_user, seed_openai_provider
from tests.support.fakes import FakeHarnessAgent
from tests.support.http import chat_ws_path, ws_connect


@pytest.fixture
async def cluster(env, monkeypatch):
    client, server, admin = env
    await seed_openai_provider(client, admin)
    auth = await create_user(client, admin, username="employee", permissions=["experts"])
    owner = server.services.user_repo.get_by_username("employee").id
    assigned = await client.put(
        f"/api/users/{owner}/models",
        headers=admin,
        json={"model_refs": ["openai/gpt-4o"], "expected_revision": "0"},
    )
    assigned.raise_for_status()
    repo = server.services.execution_repo
    repo.configure_topology({"original": "http://original", "other": "http://other"})
    repo.enable_placements()
    for node in ("original", "other"):
        repo.register(node, "boot", "worker", container_id=node)
    server.services.agent_repo.create(
        agent_id="expert", user_id=owner, name="Expert", creation_executor=("original", "boot")
    )
    for thread in ("thread", "second"):
        server.services.thread_repo.insert(
            thread_id=thread,
            agent_id="expert",
            user_id=owner,
            channel_type="dashboard",
            session_key=thread,
        )
    service = ExecutionService(repo, node="original", incarnation="boot", role="worker")
    monkeypatch.setattr(server, "execution", service)
    monkeypatch.setattr(
        server.app_runtime.gateway.processor, "execution", GatewayExecution(server, service)
    )
    no_worker = Mock(side_effect=AssertionError("text admission attempted a Worker connection"))
    monkeypatch.setattr("websockets.asyncio.client.connect", no_worker)

    def offline():
        with repo.db.transaction() as conn:
            conn.execute("UPDATE execution_nodes SET lease_until=0 WHERE node_id='original'")
        repo.expire_nodes()
        with pytest.raises(ExecutionConflict):
            repo.runtime_grant(owner, "expert")

    upstream = httpx.ASGITransport(app=build_control_app(server))
    async with httpx.AsyncClient(
        transport=upstream,
        mounts={"http://original": httpx.ASGITransport(app=client._mosswork_app)},
    ) as control:
        web = build_web_app(
            server, "http://other", control_url="http://control", runtime_client=control
        )
        yield web, client._mosswork_app, repo, owner, chat_ws_path("expert", auth), offline
    no_worker.assert_not_called()


def turn():
    return {
        "type": "user_turn",
        "client_request_id": "stable-request",
        "thread_id": "thread",
        "text": "hello",
        "session_key": "",
        "messages": [{"role": "user", "content": "hello"}],
        "mcp_servers": [],
        "knowledge_base_ids": [],
        "conversation_mode": "ask",
    }


async def test_model_assignment_on_control_without_gateway(env_with_provider, monkeypatch):
    client, server, admin = env_with_provider
    employee = await create_user(client, admin, username="employee")
    owner = server.services.user_repo.get_by_username("employee").id
    monkeypatch.setattr("octop.infra.execution.roles.require_initialized", lambda db: None)
    control = ControlProcess(server.paths.root)
    control._started = True
    path = f"/api/users/{owner}/models"
    body = {"model_refs": ["openai/gpt-4o"], "expected_revision": "0"}
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(
                app=build_control_app(control), raise_app_exceptions=False
            ),
            base_url="http://control",
        ) as api:
            assert (await api.put(path, headers=employee, json=body)).status_code == 403
            saved = await api.put(path, headers=admin, json=body)
            stored = await api.get(path, headers=admin)
            assert stored.json()["model_refs"] == body["model_refs"]
            assert saved.status_code == 200, saved.text
            assert saved.json() == stored.json()
            assert saved.json()["revision"] != "0"
            assert (await api.put(path, headers=admin, json=body)).status_code == 409
    finally:
        await control.stop()


@pytest.mark.parametrize("entry", ["rest", "ws"])
async def test_completed_text_has_one_standard_history_turn_per_request(
    cluster, env, monkeypatch, entry
):
    web, _, repo, owner, ws_path, _ = cluster
    client, server, admin = env
    employee = await auth_header(client, username="employee")
    outsider = await create_user(client, admin, username="outsider", permissions=["experts"])
    service = server.execution
    signing_key = Ed25519PrivateKey.generate()
    monkeypatch.setattr("octop.infra.execution.runtime_grants._private_key", lambda: signing_key)
    processor = server.app_runtime.gateway.processor
    monkeypatch.setattr(server.app_runtime.agent_registry, "execution", processor.execution)
    monkeypatch.setattr(
        processor.hitl_coordinator,
        "resolve_ask_pending",
        lambda *args, **kwargs: SimpleNamespace(thread_id="second"),
    )
    calls = []

    async def stream(harness, request):
        calls.append(request["thread_id"])
        for text in ("model ", "reply"):
            yield {"type": "token", "content": text}
        yield {
            "type": "state_snapshot",
            "data": {
                "messages": [
                    HumanMessage(content="hello", id=f"human-{len(calls)}"),
                    AIMessage(content="model reply", id=f"answer-{len(calls)}"),
                ]
            },
        }

    monkeypatch.setattr(FakeHarnessAgent, "stream", stream)
    history = "/api/agents/expert/threads/thread/history"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=web), base_url="http://web"
    ) as edge:

        async def submit(key):
            if entry == "ws":
                async with ws_connect(web, ws_path) as socket:
                    await socket.send_json({**turn(), "client_request_id": key})
                    return (await socket.receive_json())["execution_id"]
            receipt = await edge.post(
                "/api/executions",
                headers=employee,
                json={
                    "agent_id": "expert",
                    "thread_id": "thread",
                    "request_id": key,
                    "text": "hello",
                },
            )
            assert receipt.status_code == 202, receipt.text
            return receipt.json()["run_id"]

        for key in ("first", "second"):
            identity = await submit(key)
            claimed = repo.claim("original", "boot")
            assert (claimed["run_id"], claimed["user_id"]) == (identity, owner)
            await service._execute(claimed)
            assert repo.get(identity)["state"] == "completed"
            assert await submit(key) == identity
            assert repo.claim("original", "boot") is None
            response = await edge.get(history, headers=employee)
            assert response.status_code == 200, response.text
            assert [(msg["role"], msg["content"]) for msg in response.json()["messages"]] == [
                ("user", [{"type": "text", "text": "hello"}]),
                ("assistant", [{"type": "text", "text": "model reply"}]),
            ] * len(calls)
        assert calls == ["thread", "thread"]
        other_history = history.replace("/thread/", "/second/")
        assert (await edge.get(other_history, headers=employee)).json()["messages"] == []
        assert (await edge.get(history, headers=outsider)).status_code in {403, 404}
        denied = await edge.post(
            "/api/executions",
            headers=outsider,
            json={
                "agent_id": "expert",
                "thread_id": "thread",
                "request_id": "first",
                "text": "hello",
            },
        )
        assert denied.status_code in {403, 404}


@pytest.mark.parametrize("entry", ["rest", "ws"])
async def test_durable_history_write_failure_prevents_completion(cluster, env, monkeypatch, entry):
    web, _, repo, _, path, _ = cluster
    client, server, _ = env
    key = "history-failure"
    if entry == "ws":
        async with ws_connect(web, path) as socket:
            await socket.send_json({**turn(), "client_request_id": key})
            identity = (await socket.receive_json())["execution_id"]
    else:
        employee = await auth_header(client, username="employee")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=web), base_url="http://web"
        ) as edge:
            accepted = await edge.post(
                "/api/executions",
                headers=employee,
                json={
                    "agent_id": "expert",
                    "thread_id": "thread",
                    "request_id": key,
                    "text": "hello",
                },
            )
            accepted.raise_for_status()
            identity = accepted.json()["run_id"]
    writer = Mock(side_effect=OSError("projection unavailable"))
    monkeypatch.setattr(server.services.thread_message_repo, "append_if_ready", writer)
    claim = repo.claim("original", "boot")
    await server.execution._execute(claim)
    writer.assert_called_once()
    assert claim["run_id"] == identity
    assert repo.get(identity)["state"] == "unknown"


def legacy_receipt(repo, owner, key, *, damage=None):
    text = "repeat question"
    request = {
        "mode": "harness",
        "message_indices": [],
        "request": {
            "thread_id": "thread",
            "messages": [{"role": "user", "content": text}],
        },
    }
    if damage == "owner":
        request["request"]["user"] = str(owner + 1)
    repo.submit(
        user=owner, agent="expert", thread="thread", operation="chat", key=key, request=request
    )
    claimed = repo.claim("original", "boot", guarded=True)
    identity = claimed["run_id"]
    fence = (identity, "original", "boot", claimed["token"])
    repo.begin_claim(*fence)
    human = {"type": "human", "content": text, "id": "human-" + key}
    answer = {"type": "ai", "content": "confirmed", "id": "ai-" + key}
    snapshot = {"type": "state_snapshot", "data": {"messages": [human, answer]}}
    frames = [
        {"type": "token", "content": "incomplete" if damage == "token" else "confirmed"},
        snapshot,
        snapshot,
    ]
    if damage == "tool":
        frames.append({"type": "tool_result"})
    if damage == "wrong-thread":
        request["request"]["thread_id"] = "second"
    for index in range(18):
        repo.append(
            *fence,
            key=f"frames-{index}",
            payload={
                "type": "execution.frames",
                "frames": frames if index == 12 else [{"type": "state_update", "data": None}],
            },
        )
    repo.transition(*fence, "failed" if damage == "failed" else "completed")
    with repo.db.transaction() as conn:
        if damage == "gap":
            conn.execute("DELETE FROM execution_events WHERE run_id=? AND seq=7", (identity,))
        if damage == "wrong-thread":
            conn.execute(
                "UPDATE execution_runs SET request_json=? WHERE run_id=?",
                (json.dumps(request, separators=(",", ":")), identity),
            )
    return identity


async def test_offline_control_merges_receipts_and_projection_in_original_order(cluster, env):
    from dataclasses import replace

    web, _, repo, owner, _, offline = cluster
    client, server, admin = env
    employee = await auth_header(client, username="employee")
    outsider = await create_user(client, admin, username="outsider", permissions=["experts"])
    messages = server.services.thread_message_repo
    identities = []
    for index in range(2):
        identity = legacy_receipt(repo, owner, f"old-{index}")
        identities.append(identity)
        with repo.db.transaction() as conn:
            conn.execute(
                "UPDATE execution_runs SET created_at=?, updated_at=? WHERE run_id=?",
                (100 + 10 * index, 101 + 10 * index, identity),
            )
    original = message_input(AIMessage(content="existing", id="existing"))
    messages.append_if_ready("thread", [replace(original, created_at=105)])
    offline()
    path = "/api/agents/expert/threads/thread/history"
    expected = [
        f"execution:{identities[0]}:user",
        f"execution:{identities[0]}:assistant",
        "existing",
        f"execution:{identities[1]}:user",
        f"execution:{identities[1]}:assistant",
    ]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=web), base_url="http://web"
    ) as edge:
        for _ in range(2):
            response = await edge.get(path, headers=employee)
            assert response.status_code == 200, response.text
            assert [msg["id"] for msg in response.json()["messages"]] == expected
        for offset in range(6):
            body = (
                await edge.get(path, headers=employee, params={"offset": offset, "limit": 2})
            ).json()
            end = len(expected) - offset
            assert [msg["id"] for msg in body["messages"]] == expected[max(0, end - 2) : end]
            assert body["has_more"] == (end > 2)
        assert (await edge.get(path, headers=admin, params={"as_user": owner})).json()[
            "messages"
        ] == response.json()["messages"]
        assert (
            await edge.get(path, headers=outsider, params={"as_user": owner})
        ).status_code == 403
        assert (await edge.get(path, headers=outsider)).status_code == 404
        assert (await edge.get(path, headers=admin)).status_code == 404
        assert (await edge.get(path)).status_code == 401
        assert (await edge.get(path.replace("/thread/", "/second/"), headers=employee)).json()[
            "messages"
        ] == []
    assert messages.head("thread") == 1


async def test_only_confirmed_missing_turns_are_visible(cluster, env):
    web, _, repo, owner, _, offline = cluster
    client, server, _ = env
    employee = await auth_header(client, username="employee")
    for damage in ("owner", "gap", "tool", "token", "failed", "wrong-thread"):
        legacy_receipt(repo, owner, damage, damage=damage)
    duplicate = legacy_receipt(repo, owner, "projected")
    with repo.db.transaction() as conn:
        conn.execute("UPDATE execution_runs SET created_at=100,updated_at=101")
    server.services.thread_message_repo.append_if_ready(
        "thread", [message_input(AIMessage(content="from projection", id="ai-projected"))]
    )
    offline()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=web), base_url="http://web"
    ) as edge:
        body = (
            await edge.get("/api/agents/expert/threads/thread/history", headers=employee)
        ).json()
        assert [msg["id"] for msg in body["messages"]] == ["ai-projected"]
        assert repo.get(duplicate)["state"] == "completed"


async def test_offline_control_preserves_approval_card_and_unprojected_status(cluster, env):
    web, _, repo, owner, _, offline = cluster
    client, server, _ = env
    employee = await auth_header(client, username="employee")
    repo.submit(
        user=owner, agent="expert", thread="thread", operation="chat", key="pause", request={}
    )
    run = repo.claim("original", "boot")
    fence = (run["run_id"], "original", "boot", run["token"])
    card = {"pending_id": "p", "action_requests": [{"name": "review"}], "review_configs": []}
    repo.append(
        *fence,
        key="card",
        payload={
            "type": "execution.frames",
            "frames": [{"type": "hitl_required", "request": card}],
        },
    )
    repo.transition(*fence, "awaiting_approval", approval_id="p")
    path = "/api/agents/expert/threads/thread/history"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=web), base_url="http://web"
    ) as edge:
        history = (await edge.get(path, headers=employee)).json()
        assert history["active_execution"]["state"] == "awaiting_approval"
        assert history["hitl_pending"] == card
        offline()
        server.services.thread_message_repo.mark_projection("second", "pending")
        unread = await edge.get(path.replace("/thread/", "/second/"), headers=employee)
        assert unread.status_code == 200
        assert unread.json()["history_status"] == "pending"


@pytest.mark.parametrize(
    "first_on_worker", [False, True], ids=["offline-first-submit", "existing-worker-receipt"]
)
async def test_offline_text_recovers_original_run(cluster, first_on_worker):
    web, worker, repo, owner, path, offline = cluster
    if not first_on_worker:
        offline()
    async with ws_connect(worker if first_on_worker else web, path) as socket:
        await socket.send_json(turn())
        first = await socket.receive_json()
    assert first["state"] == "queued"
    if first_on_worker:
        offline()
    async with ws_connect(web, path) as socket:
        retry = turn()
        retry["request_id"] = retry.pop("client_request_id")
        await socket.send_json(retry)
        assert await socket.receive_json() == first
        await socket.send_json({"type": "ping"})
        assert await socket.receive_json() == {"type": "pong"}
    run = repo.by_request(user=owner, operation="chat", key="stable-request")
    assert run["run_id"] == first["execution_id"]
    assert len(repo.list_runs(state="queued")) == 1
    assert repo.claim("other", "boot") is None
    metadata = json.loads(run["request_json"])["message"]["metadata"]
    assert metadata["mcp_servers"] == metadata["knowledge_base_ids"] == []
    assert metadata["conversation_mode"] == "ask"
    async with ws_connect(web, path) as socket:
        await socket.send_json(
            {**turn(), "text": "different", "messages": [{"role": "user", "content": "different"}]}
        )
        assert (await socket.receive_json())["type"] == "error"
    assert len(repo.list_runs(state="queued")) == 1


async def test_offline_replay_resumes_inside_batch_and_checks_thread(cluster):
    web, _, repo, _, path, offline = cluster
    async with ws_connect(web, path) as socket:
        await socket.send_json(turn())
        accepted = await socket.receive_json()
    run = repo.claim("original", "boot")
    fence = (run["run_id"], "original", "boot", run["token"])
    seq = repo.append(
        *fence,
        key="batch",
        payload={
            "frames": [{"type": "token", "content": "one"}, {"type": "token", "content": "two"}]
        },
    )
    repo.transition(*fence, "completed", final_frames=[{"type": "done"}])
    offline()
    resume = {
        "type": "subscribe",
        "thread_id": "thread",
        "execution_id": accepted["execution_id"],
        "event_seq": seq,
        "event_index": 0,
    }
    async with ws_connect(web, path) as socket:
        await socket.send_json(resume)
        assert (await socket.receive_json())["type"] == "turn_status"
        frames = await socket.drain_turn()
        assert [frame["type"] for frame in frames] == ["token", "done"]
        assert (frames[0]["content"], frames[0]["event_seq"], frames[0]["event_index"]) == (
            "two",
            seq,
            1,
        )
    async with ws_connect(web, path) as socket:
        await socket.send_json({**resume, "thread_id": "second"})
        with pytest.raises(WebSocketDisconnect) as exc:
            await socket.receive_json()
        assert exc.value.code == 4003


async def test_pinned_worker_executes_offline_employee_turn_after_recovery(
    cluster, env, monkeypatch
):
    web, _, repo, _, path, offline = cluster
    _, server, _ = env
    offline()
    async with ws_connect(web, path) as socket:
        await socket.send_json({**turn(), "model": "openai/gpt-4o", "reasoning_mode": "auto"})
        receipt = await socket.receive_json()
        repo.record_stop(
            "original",
            "boot",
            {"container_id": "original", "running": False, "finished_at": 1, "sandboxes": []},
        )
        replacement = ExecutionService(
            repo, node="original", incarnation="replacement", role="worker", container_id="original"
        )
        adapter = GatewayExecution(server, replacement)
        monkeypatch.setattr(server, "execution", replacement)
        monkeypatch.setattr(server.app_runtime.gateway.processor, "execution", adapter)
        monkeypatch.setattr(server.app_runtime.agent_registry, "execution", adapter)
        await replacement.start()
        frames = await socket.drain_turn()
        assert frames[-1]["type"] == "done", frames
        assert all(frame["execution_id"] == receipt["execution_id"] for frame in frames)
        result = repo.get(receipt["execution_id"])
        assert (result["state"], result["node_id"], result["incarnation"]) == (
            "completed",
            "original",
            "replacement",
        )
        thread = server.services.thread_repo.get("thread")
        assert (thread.model_ref, thread.reasoning_mode) == ("openai/gpt-4o", "auto")


@pytest.mark.parametrize(
    "change",
    [
        {"skills": ["skill"]},
        {"mcp_servers": ["tool"]},
        {"text": "/approve"},
        {"delivery": "steer"},
        {"messages": [{"role": "user", "content": [{"type": "file"}]}]},
        {"future_option": True},
        {"client_request_id": None},
    ],
)
def test_interactive_or_ambiguous_frames_keep_worker_path(change):
    assert not is_text_turn({**turn(), **change})
