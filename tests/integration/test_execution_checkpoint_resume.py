import asyncio
import base64
import hashlib
import json
import os
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from langchain.agents import create_agent
from langchain.agents.middleware import HumanInTheLoopMiddleware
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from moss_harness.protocols.langgraph import LangGraphProtocol
from moss_harness.request import ChatRequest

from octop.api.control import build_control_app
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import PostgresPool, SqlitePool
from octop.infra.db.repos.agents import AgentRepo
from octop.infra.db.repos.execution import ExecutionConflict, ExecutionRepo, wire
from octop.infra.db.repos.execution_resume import claim_resume, request_resume, seal_pause
from octop.infra.db.repos.threads import ThreadRepo
from octop.infra.db.repos.users import UserRepo
from octop.infra.execution.checkpoint_resume import inspect_pause, resume_pause, run_metadata
from octop.infra.execution.control_tasks import transition_receipt
from octop.infra.execution.gateway import GatewayExecution
from octop.infra.execution.recovery import apply_certificate
from octop.infra.execution.service import ExecutionService
from octop.infra.gateway.hitl.stream_compat import install_harness_hitl_compat
from tests.support.postgresql import requires_postgresql


class LocalModel(BaseChatModel):
    history: Path
    tool_name: str = "record"

    @property
    def _llm_type(self):
        return "checkpoint-fixture"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        answered = any(isinstance(message, ToolMessage) for message in messages)
        with self.history.open("a") as output:
            print("continue" if answered else "start", file=output)
        arguments = (
            {"questions": [{"question": "Which report?"}]}
            if self.tool_name == "ask_user_question"
            else {}
        )
        reply = (
            AIMessage(content="finished")
            if answered
            else AIMessage(
                content="",
                tool_calls=[{"name": self.tool_name, "args": arguments, "id": "operation-71"}],
            )
        )
        return ChatResult(generations=[ChatGeneration(message=reply)])


def build_graph(directory, saver, policy=True):
    def record() -> str:
        """Record one authorized action."""
        with (directory / "actions").open("a") as output:
            print("effect", file=output)
        return "recorded"

    return create_agent(
        LocalModel(history=directory / "model"),
        [record],
        middleware=[HumanInTheLoopMiddleware({"record": policy})],
        checkpointer=saver,
    )


class LocalChannel:
    async def close(self):
        pass

    def __init__(self, repo, node, boot):
        self.repo, self.node, self.boot = repo, node, boot

    async def request(self, action, *, run_id, token, **kwargs):
        fence = (run_id, self.node, self.boot, token)
        if action == "checkpoint-seal":
            return seal_pause(self.repo, *fence, kwargs["seal"])
        if action == "state":
            return self.repo.get(run_id)
        if action == "begin":
            return self.repo.begin_claim(*fence)
        if action == "event":
            return self.repo.append(*fence, **kwargs)
        if action == "transition":
            return transition_receipt(
                self.repo, *fence, failure=kwargs.pop("payload", None), **kwargs
            )
        return getattr(self.repo, action)(*fence, **kwargs)


def worker(directory, repo, graph, run, *, auth=None):
    agent = SimpleNamespace(graph=graph, _invocation=nullcontext)
    registry = SimpleNamespace(
        uses_managed_backend_for=lambda _: False,
        _mosswork_harness_or_none=lambda _: agent,
        get_agent=lambda _: agent,
        get_thread_model=lambda *_: None,
        _thread_execution_lock=lambda *_: nullcontext(),
        _track_invocation=lambda *_: nullcontext(),
        _prepare_stream_request=lambda _, turn: turn,
        _stream_model_label=lambda *_: "fixture",
        _apply_pending_bootstrap_graph_refresh=lambda _: None,
        cancel_stream=lambda *_: None,
    )

    def stream(_, turn):
        request = ChatRequest.coerce(turn)
        return LangGraphProtocol(graph=graph).stream(
            request.normalize_messages(), request.to_runnable_config(), durability="sync"
        )

    registry.stream = stream
    server = SimpleNamespace(
        app_runtime=SimpleNamespace(
            agent_registry=registry, gateway=SimpleNamespace(processor=None)
        ),
        services=SimpleNamespace(agent_repo=AgentRepo(repo.db)),
        employee_resources=SimpleNamespace(authorize=auth or AsyncMock()),
    )
    service = ExecutionService(
        repo, node=run["node_id"], incarnation=run["incarnation"], role="worker"
    )
    service.node_channel = LocalChannel(repo, service.node, service.incarnation)
    GatewayExecution(server, service)
    return service


def control_database(directory, dialect):
    if dialect == "postgresql":
        return PostgresPool(os.environ["MOSSWORK_TEST_DATABASE_URL"])
    return SqlitePool(directory / "control.sqlite")


async def run_source(directory, run, dialect):
    install_harness_hitl_compat()
    pool = control_database(directory, dialect)
    async with AsyncSqliteSaver.from_conn_string(str(directory / "source.sqlite")) as saver:
        service = worker(directory, ExecutionRepo(pool), build_graph(directory, saver), run)

        async def stop_at_saved_approval(active, commands):
            return None

        service._wait_approval = stop_at_saved_approval
        await service._execute(run)
        await service.close()
    pool.close()


@pytest.fixture(
    params=[
        "sqlite",
        pytest.param("postgresql", marks=[requires_postgresql, pytest.mark.postgresql]),
    ]
)
async def paused(request, tmp_path):
    pool = control_database(tmp_path, request.param)
    if request.param == "postgresql":
        with pool.transaction() as conn:
            conn.execute("DROP SCHEMA public CASCADE")
            conn.execute("CREATE SCHEMA public")
    run_migrations(pool)
    repo = ExecutionRepo(pool)
    repo.configure_topology({"source": "https://source", "target": "https://target"})
    repo.enable_placements()
    repo.configure_sandbox_budget(total=4 * 256 * 1024**2, sandbox=256 * 1024**2)
    for node in ("source", "target"):
        repo.register(
            node, node + "-boot", "worker", container_id=node, capacity=2, sandbox_slots=2, ttl=300
        )
    user = UserRepo(pool).create(username="employee", role="user")
    AgentRepo(pool).create(
        agent_id="agent", name="Agent", user_id=user, creation_executor=("source", "source-boot")
    )
    ThreadRepo(pool).insert(
        thread_id="thread",
        agent_id="agent",
        user_id=user,
        channel_type="dashboard",
        session_key="thread",
    )
    repo.submit(
        user=user,
        agent="agent",
        thread="thread",
        operation="chat",
        key="original",
        request={
            "mode": "harness",
            "request": {"messages": "do it", "thread_id": "thread", "user": str(user)},
        },
    )
    run = repo.claim("source", "source-boot", guarded=True)
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "tests.integration.test_execution_checkpoint_resume",
        str(tmp_path),
        json.dumps(run),
        request.param,
        cwd=Path(__file__).resolve().parents[2],
        stderr=asyncio.subprocess.PIPE,
    )
    _, errors = await asyncio.wait_for(process.communicate(), 40)
    assert process.returncode == 0, errors.decode()
    row = repo.get(run["run_id"])
    assert row["state"] == "awaiting_approval", errors.decode()
    seal = next(
        event["payload"]["seal"]
        for event in repo.events(run["run_id"], user=user)
        if event["event_key"].startswith("checkpoint.pause.")
    )
    assert seal["approval_id"] == row["approval_id"]
    assert seal["operation_id"] == "operation-71"
    assert (tmp_path / "model").read_text().splitlines() == ["start"]
    shutil.copyfile(tmp_path / "source.sqlite", tmp_path / "target.sqlite")
    try:
        yield repo, run, seal
    finally:
        pool.close()


def restore(repo, run, directory, monkeypatch):
    repo.record_stop(
        "source",
        "source-boot",
        {"container_id": "source", "running": False, "finished_at": "observed", "sandboxes": []},
    )
    challenge = repo.freeze_workspace(run["agent_id"], "target", "source-boot")
    signer = Ed25519PrivateKey.generate()
    authority = directory / "test-authority.json"
    kind = "restored-snapshot-v1"
    authority.write_text(
        json.dumps(
            {
                "keys": {kind: base64.b64encode(signer.public_key().public_bytes_raw()).decode()},
                "cluster": challenge["cluster"],
                "machines": {"target": "test-machine"},
            }
        )
    )
    monkeypatch.setenv("MOSSWORK_RECOVERY_TRUST_FILE", str(authority))
    proof = {
        "kind": kind,
        "challenge": challenge,
        "target_machine": "test-machine",
        "target_boot": "target-boot",
        "snapshot_at": challenge["frozen_at"],
        "verified_at": challenge["frozen_at"],
        "volume_name": "mosswork_workspace_" + "a" * 24,
        "volume_agent_label": run["agent_id"],
        "snapshot_id": "backup-snapshot",
        "checkpoint_id": "backup-set",
        "archive_manifest_sha256": "a" * 64,
        "restored_manifest_sha256": "a" * 64,
        "consistency": "volume-memory-and-checkpoint",
    }
    certificate = directory / "test-recovery.json"
    certificate.write_text(
        wire(
            {
                "payload": proof,
                "signature": base64.b64encode(signer.sign(wire(proof).encode())).decode(),
            }
        )
    )
    assert apply_certificate(repo, certificate)["version"] == 2


@pytest.mark.parametrize("choice", ["approve", "reject", "respond"])
async def test_cross_process_resume_keeps_execution_and_operation(
    paused, tmp_path, choice, monkeypatch
):
    repo, run, seal = paused
    decision = {
        "approval_id": seal["approval_id"],
        "decisions": [{"type": choice, "message": "employee decision"}],
    }
    restore(repo, run, tmp_path, monkeypatch)
    for _ in range(2):
        request_resume(repo, run["run_id"], run["user_id"], "decision-1", decision)
    with ThreadPoolExecutor(2) as pool:
        claims = list(pool.map(lambda _: claim_resume(repo, "target", "target-boot"), range(2)))
    (recovered,) = [item for item in claims if item]
    assert (
        recovered["run_id"],
        recovered["request_key"],
        recovered["user_id"],
        recovered["thread_id"],
    ) == (run["run_id"], "original", run["user_id"], "thread")
    async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "target.sqlite")) as saver:
        graph = build_graph(tmp_path, saver)
        service = worker(tmp_path, repo, graph, recovered)
        await service._execute(recovered)
        await service.close()
        snapshot = await graph.aget_state({"configurable": {"thread_id": "thread"}})
        assert not snapshot.next
        assert [
            message.tool_call_id
            for message in snapshot.values["messages"]
            if isinstance(message, ToolMessage)
        ] == ["operation-71"]
    assert repo.get(run["run_id"])["state"] == "completed"
    assert (tmp_path / "model").read_text().splitlines() == ["start", "continue"]
    assert (
        (tmp_path / "actions").read_text().splitlines() if (tmp_path / "actions").exists() else []
    ) == (["effect"] if choice == "approve" else [])
    request_resume(repo, run["run_id"], run["user_id"], "decision-1", decision)
    assert claim_resume(repo, "target", "target-boot") is None


async def test_resume_waits_for_target_slots_and_reclaims_idle_box(paused, tmp_path, monkeypatch):
    repo, run, seal = paused
    restore(repo, run, tmp_path, monkeypatch)
    user = run["user_id"]
    decision = {"approval_id": seal["approval_id"], "decisions": [{"type": "approve"}]}
    request_resume(repo, run["run_id"], user, "decision", decision)
    target = ("target", "target-boot")
    for name in ("first", "second"):
        AgentRepo(repo.db).create(agent_id=name, name=name, user_id=user, creation_executor=target)

    def occupy(agent):
        ThreadRepo(repo.db).insert(
            thread_id=agent,
            agent_id=agent,
            user_id=user,
            channel_type="dashboard",
            session_key=agent,
        )
        repo.submit(user=user, agent=agent, thread=agent, operation="chat", key=agent, request={})
        return repo.claim(*target)

    repo.configure(running=1, queued=8, user_queued=8)
    first = occupy("first")
    assert claim_resume(repo, *target) is None
    repo.configure(running=3, queued=8, user_queued=8)
    second = occupy("second")
    assert claim_resume(repo, *target) is None  # target full while cluster has room
    for active in (first, second):
        repo.transition(active["run_id"], *target, active["token"], "completed")
    same_agent = occupy("agent")
    assert claim_resume(repo, *target) is None  # agent full while target has room
    repo.transition(same_agent["run_id"], *target, same_agent["token"], "completed")
    memory = repo.sandbox_memory("target")
    token = repo.reserve_sandbox(*target, "first", "box1", memory)
    assert repo.reserve_sandbox(*target, "second", "box2", memory)
    assert claim_resume(repo, *target) is None
    assert repo.sandbox_pressure("target")
    assert repo.active(run["thread_id"])["state"] == "unknown"
    repo.release_sandbox(*target, "box1", token)
    assert claim_resume(repo, *target)["run_id"] == run["run_id"]
    assert repo.node_overview()[1]["executing_count"] == 1


async def test_failed_claims_keep_session_and_external_operations(paused, tmp_path, monkeypatch):
    repo, run, seal = paused
    identity, user = run["run_id"], run["user_id"]
    decision = {"approval_id": seal["approval_id"], "decisions": [{"type": "approve"}]}
    repo.command(identity, user=user, key="same-command", kind="approval", payload=decision)
    with repo.db.transaction() as conn:
        conn.execute("UPDATE execution_nodes SET lease_until=0 WHERE node_id='source'")
    repo.expire_nodes()
    with pytest.raises(ExecutionConflict, match="checkpoint_restore_unconfirmed"):
        request_resume(repo, identity, user, "same-command", decision)
    restore(repo, run, tmp_path, monkeypatch)
    with pytest.raises(ExecutionConflict, match="execution_not_found"):
        request_resume(repo, identity, user + 1, "same-command", decision)
    with pytest.raises(ExecutionConflict, match="command_identity_conflict"):
        request_resume(repo, identity, user, "new-command", decision)
    with repo.db.transaction() as conn:
        conn.execute(
            "INSERT INTO execution_tools VALUES(?,?,?,?,?,?,?)",
            (identity, "original-device-op", "device", 1, "{}", "unknown", None),
        )
    with pytest.raises(ExecutionConflict, match="checkpoint_effect_unconfirmed"):
        request_resume(repo, identity, user, "same-command", decision)
    assert repo.active(run["thread_id"])["state"] == "unknown"
    assert repo.tool(identity, "original-device-op")["state"] == "unknown"
    with repo.db.transaction() as conn:
        conn.execute(
            "UPDATE execution_tools SET state='completed',result_json='{}' WHERE run_id=?",
            (identity,),
        )
    request_resume(repo, identity, user, "same-command", decision)
    with pytest.raises(ExecutionConflict, match="executor_fenced"):
        claim_resume(repo, "target", "wrong-boot")
    with repo.db.transaction() as conn:
        conn.execute("UPDATE users SET disabled=1 WHERE id=?", (user,))
    assert claim_resume(repo, "target", "target-boot") is None
    with repo.db.transaction() as conn:
        conn.execute("UPDATE users SET disabled=0 WHERE id=?", (user,))
        conn.execute("UPDATE execution_placements SET version=version+1 WHERE agent_id='agent'")
    assert claim_resume(repo, "target", "target-boot") is None
    assert not (tmp_path / "actions").exists()


@pytest.mark.parametrize(
    "fault", ["changed-data", "later-head", "extra-write", "dynamic-policy", "revoked"]
)
async def test_target_refuses_changed_checkpoint_before_effect(
    paused, tmp_path, monkeypatch, fault
):
    repo, run, seal = paused
    restore(repo, run, tmp_path, monkeypatch)
    decision = {"approval_id": seal["approval_id"], "decisions": [{"type": "approve"}]}
    request_resume(repo, run["run_id"], run["user_id"], "original-decision", decision)
    claimed = claim_resume(repo, "target", "target-boot")
    auth = AsyncMock()
    async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "target.sqlite")) as saver:
        graph = build_graph(
            tmp_path,
            saver,
            {"allowed_decisions": ["approve"], "when": lambda _: True}
            if fault == "dynamic-policy"
            else True,
        )
        saved = await saver.aget_tuple({"configurable": {"thread_id": "thread"}})
        if fault == "changed-data":
            saved.checkpoint["channel_values"]["messages"][0].content = "different input"
            await saver.aput(saved.config, saved.checkpoint, saved.metadata, {})
        elif fault == "later-head":
            await graph.aupdate_state(
                saved.config, {"messages": [AIMessage(content="later")]}, as_node="model"
            )
        elif fault == "extra-write":
            await saver.aput_writes(
                saved.config, [("__resume__", [True])], saved.pending_writes[0][0]
            )
        elif fault == "revoked":
            auth.side_effect = [None, ExecutionConflict("resource_not_assigned")]
        assert await inspect_pause(graph, {**run, "thread_id": "other"}, []) is None
        assert await inspect_pause(graph, {**run, "request_key": "other"}, []) is None
        service = worker(tmp_path, repo, graph, claimed, auth=auth)
        await service._execute(claimed)
        await service.close()
    assert repo.get(run["run_id"])["state"] == "unknown"
    assert not (tmp_path / "actions").exists()
    assert (tmp_path / "model").read_text().splitlines() == ["start"]
    assert claim_resume(repo, "target", "target-boot") is None


async def test_native_harness_reopens_ask_user_checkpoint(tmp_path):
    from moss_harness import HarnessAgent, HarnessAgentConfig
    from moss_harness.config import ModelConfig, ProviderConfig
    from moss_harness.llm.factory import ChatModelFactory

    provider = ProviderConfig(
        id="test", api_key="fixture", base_url="http://invalid", models=[ModelConfig(id="model")]
    )
    factory = ChatModelFactory([provider])
    factory._cache["test/model"] = LocalModel(
        history=tmp_path / "model", tool_name="ask_user_question"
    )
    cfg = HarnessAgentConfig(
        name="test",
        workspace_dir=tmp_path,
        providers=[provider],
        default_model="test/model",
        bootstrap_enabled=False,
        session_log_enabled=False,
        memory_enabled=False,
        ask_user_enabled=True,
        model_retry_enabled=False,
        tool_guard_enabled=False,
    )
    run = {
        "run_id": "run-test",
        "user_id": 7,
        "agent_id": "personal",
        "thread_id": "thread",
        "operation": "chat",
        "request_key": "request",
        "request_json": "{}",
    }
    source = HarnessAgent(cfg, model_factory=factory)
    try:
        async for _ in source.stream(
            {"messages": "choose a report", "thread_id": "thread", "metadata": run_metadata(run)}
        ):
            pass
        seal = await inspect_pause(source.graph, run, "v1")
        assert seal and seal["allowed"] == ["respond"]
    finally:
        await source.aclose()
    target = HarnessAgent(cfg, model_factory=factory)
    try:
        decision = {
            "approval_id": seal["approval_id"],
            "decisions": [{"type": "respond", "message": "weekly"}],
        }
        async for _ in resume_pause(
            target.graph, {**run, "checkpoint_resume": seal}, "v1", decision, {}, AsyncMock()
        ):
            pass
        result = await target.graph.aget_state({"configurable": {"thread_id": "thread"}})
        assert result.next == ()
        assert [
            (message.tool_call_id, message.content)
            for message in result.values["messages"]
            if isinstance(message, ToolMessage)
        ] == [("operation-71", "weekly")]
        assert (tmp_path / "model").read_text().splitlines() == ["start", "continue"]
    finally:
        await target.aclose()


async def test_control_resume_requires_employee_and_capable_target(env, tmp_path, monkeypatch):
    _, server, headers = env
    user = server.services.user_repo.get_by_username("admin").id
    repo = server.services.execution_repo
    repo.configure_topology({"source": "https://source", "target": "https://target"})
    repo.enable_placements()
    for node in ("source", "target"):
        repo.register(
            node, node + "-boot", "worker", container_id=node, capacity=2, sandbox_slots=2
        )
    server.services.agent_repo.create(
        agent_id="personal",
        user_id=user,
        name="My agent",
        creation_executor=("source", "source-boot"),
    )
    server.services.thread_repo.insert(
        thread_id="thread",
        agent_id="personal",
        user_id=user,
        channel_type="dashboard",
        session_key="thread",
    )
    registry = tmp_path / "registry.json"
    registry.write_text(
        json.dumps(
            {node: hashlib.sha256((node * 8).encode()).hexdigest() for node in ("source", "target")}
        )
    )
    monkeypatch.setenv("MOSSWORK_NODE_REGISTRY_FILE", str(registry))
    app = build_control_app(server)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://control"
    ) as client:
        accepted = await client.post(
            "/api/executions",
            headers=headers,
            json={
                "agent_id": "personal",
                "thread_id": "thread",
                "request_id": "turn",
                "text": "test",
            },
        )
        assert accepted.status_code == 202, accepted.text

        async def worker_post(action, node, **data):
            return await client.post(
                "/_cluster/worker/" + action,
                headers={"Authorization": "Bearer " + node * 8},
                json={"node": node, "incarnation": node + "-boot", **data},
            )

        run = (await worker_post("claim", "source", guarded_claim=True)).json()
        fence = {"run_id": run["run_id"], "token": run["token"]}
        assert (await worker_post("begin", "source", **fence)).is_success
        seal = {
            "approval_id": "a" * 32,
            "checkpoint_id": "test-saved",
            "operation_id": "operation-71",
            "digest": "a" * 64,
            "request_digest": "b" * 64,
            "allowed": ["respond"],
        }
        assert (await worker_post("checkpoint-seal", "source", seal=seal, **fence)).is_success
        assert (
            await worker_post(
                "transition",
                "source",
                **fence,
                state="awaiting_approval",
                approval_id=seal["approval_id"],
            )
        ).is_success
        restore(repo, run, tmp_path, monkeypatch)
        path = "/api/executions/" + run["run_id"] + "/resume-checkpoint"
        body = {
            "request_id": "decision",
            "approval_id": seal["approval_id"],
            "decisions": [{"type": "respond", "message": "weekly"}],
        }
        assert (await client.post(path, json=body)).status_code == 401
        assert (
            await client.post(
                path, json={**body, "decisions": [{"type": "approve"}]}, headers=headers
            )
        ).status_code == 409
        assert (await client.post(path, json=body, headers=headers)).status_code == 202
        assert (await worker_post("claim", "target", guarded_claim=True)).json() is None
        result = await worker_post("claim", "target", guarded_claim=True, checkpoint_resume=True)
        assert result.json()["checkpoint_resume"] == seal
        assert (await client.post(path, json=body, headers=headers)).status_code == 202


if __name__ == "__main__":
    asyncio.run(run_source(Path(sys.argv[1]), json.loads(sys.argv[2]), sys.argv[3]))
