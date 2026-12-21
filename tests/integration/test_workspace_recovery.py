import base64
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import PostgresPool, SqlitePool
from octop.infra.db.repos.agents import AgentRepo
from octop.infra.db.repos.execution import ExecutionConflict, ExecutionRepo, wire
from octop.infra.db.repos.threads import ThreadRepo
from octop.infra.db.repos.users import UserRepo
from octop.infra.execution.recovery import apply_certificate
from tests.support.postgresql import requires_postgresql


@pytest.fixture(
    params=[
        "sqlite",
        pytest.param("postgresql", marks=[requires_postgresql, pytest.mark.postgresql]),
    ]
)
def cluster(request, tmp_path):
    if request.param == "sqlite":
        database = SqlitePool(tmp_path / "workspace.db")
    else:
        database = PostgresPool(os.environ["MOSSWORK_TEST_DATABASE_URL"])
        with database.transaction() as conn:
            conn.execute("DROP SCHEMA public CASCADE")
            conn.execute("CREATE SCHEMA public")
    try:
        run_migrations(database)
        repo = ExecutionRepo(database)
        repo.configure_topology({"b": "http://b", "c": "http://c"})
        user = UserRepo(database).create(username="employee", role="user")
        AgentRepo(database).create(agent_id="legacy", user_id=user, name="Legacy")
        repo.register("b", "original", "worker", container_id="original")
        repo.record_stop(
            "b", "original", {"container_id": "original", "running": False, "finished_at": "now"}
        )
        repo.enable_placements()
        for node in ("b", "c"):
            repo.register(node, "first", "worker", container_id=node, capacity=4, sandbox_slots=4)
        yield database, repo, user
    finally:
        database.close()


def queue_chat(repo, user, agent, thread):
    ThreadRepo(repo.db).insert(
        thread_id=thread, agent_id=agent, user_id=user, channel_type="dashboard", session_key=thread
    )
    return repo.submit(
        user=user, agent=agent, thread=thread, operation="chat", key=thread, request={}
    )


def test_only_exact_stop_releases_execution_and_preserves_reconciliation(cluster):
    database, repo, user = cluster
    repo.configure(running=1, models=1, queued=8, user_queued=8)
    AgentRepo(database).create(
        agent_id="a", name="A", user_id=user, creation_executor=("b", "first")
    )
    queue_chat(repo, user, "a", "prior")
    run = repo.claim("b", "first")
    repo.reserve_model(
        run["run_id"],
        "b",
        "first",
        run["token"],
        key="known",
        provider="test",
        tokens=20,
        quota_remaining=100,
    )
    for thread in ("next", "another"):
        queue_chat(repo, user, "a", thread)
    with database.transaction() as conn:
        conn.execute("UPDATE execution_nodes SET lease_until=0 WHERE node_id='b'")
    repo.expire_nodes()
    # Neither b/original nor c/first proves that b/first stopped.
    repo.record_stop("c", "first", {"container_id": "c", "running": False, "finished_at": "now"})
    held = repo.node_overview()[0]
    assert held["unknown_held_count"] == held["running_count"] == held["cluster_running_count"] == 1
    assert held["unknown_released_count"] == held["executing_count"] == 0
    assert held["saturated_agent_count"] == 1
    assert held["queued_count"] == 2

    repo.record_stop("b", "first", {"container_id": "b", "running": False, "finished_at": "now"})
    repo.register("b", "new", "worker", container_id="new")
    released = repo.node_overview()[0]
    assert released["unknown_released_count"] == released["cluster_running_limit"] == 1
    assert released["cluster_running_count"] == released["unknown_held_count"] == 0
    assert released["running_count"] == released["saturated_agent_count"] == 0
    assert repo.route_creation(user) == "http://b"
    assert repo.active("prior")["state"] == "unknown"
    prior = {"user": user, "agent": "a", "thread": "prior", "operation": "chat", "request": {}}
    assert repo.submit(**prior, key="prior")["run_id"] == run["run_id"]
    with pytest.raises(ExecutionConflict, match="thread_already_running"):
        repo.submit(**prior, key="duplicate")
    assert repo.reconciliation(run["run_id"])["models"][0]["reserved"] == 20
    new = repo.claim("b", "new")
    assert new["thread_id"] in {"next", "another"}
    assert repo.claim("b", "new") is None
    with pytest.raises(ExecutionConflict, match="model_capacity_exceeded"):
        repo.reserve_model(
            new["run_id"],
            "b",
            "new",
            new["token"],
            key="new",
            provider="test",
            tokens=1,
            quota_remaining=100,
        )


@pytest.mark.parametrize("slots", [2, 16])
def test_full_sandboxes_request_local_reclaim_before_reservation(cluster, slots):
    database, repo, user = cluster
    memory = 256 * 1024**2
    for node in ("b", "c"):
        repo.record_stop(
            node, "first", {"container_id": node, "running": False, "finished_at": "now"}
        )
    repo.configure_sandbox_budget(total=slots * memory * 2, sandbox=memory)
    repo.configure(running=slots * 4, queued=100, user_queued=100)
    for node in ("b", "c"):
        repo.register(
            node,
            "next",
            "worker",
            container_id=node,
            capacity=slots * 2,
            sandbox_slots=slots,
            tasks_per_sandbox=2,
        )
    agents = AgentRepo(database)
    for i in range(slots + 1):
        agents.create(agent_id=f"a{i}", name=f"A{i}", user_id=user, creation_executor=("b", "next"))
    # No containers exist yet. Concurrent cold starts still need one box per expert.
    cold = []
    for i in range(slots):
        queue_chat(repo, user, f"a{i}", f"cold-{i}")
        cold.append(repo.claim("b", "next"))
    waiting = queue_chat(repo, user, f"a{slots}", "waiting")
    assert repo.claim("b", "next") is None
    assert repo.route_creation(user) == "http://c"
    assert not repo.sandbox_pressure("b")
    tokens = [repo.reserve_sandbox("b", "next", f"a{i}", f"box{i}", memory) for i in range(slots)]
    assert all(tokens)
    for run in cold:
        repo.transition(run["run_id"], "b", "next", run["token"], "completed")
    repo.release_sandbox("b", "next", "box0", tokens[0])
    tokens[0] = repo.reserve_sandbox("b", "next", "a0", "box0", memory)
    assert not repo.sandbox_pressure()
    assert repo.route_creation(user) == "http://c"
    with pytest.raises(ExecutionConflict, match="execution_capacity_exceeded"):
        agents.create(
            agent_id="rejected", name="Rejected", user_id=user, creation_executor=("b", "next")
        )
    assert agents.get("rejected") is None
    assert repo.sandbox_pressure("b") and not repo.sandbox_pressure("c")
    repo.release_sandbox("b", "next", "box0", tokens[0])
    assert not repo.sandbox_pressure("b")
    tokens[0] = repo.reserve_sandbox("b", "next", "a0", "box0", memory)
    assert repo.claim("b", "next") is None
    assert repo.sandbox_pressure("b") and not repo.sandbox_pressure("c")
    for i in range(slots):
        for j in range(2):
            queue_chat(repo, user, f"a{i}", f"chat-{i}-{j}")
    running = [repo.claim("b", "next") for _ in range(slots * 2)]
    assert all(running)
    assert repo.claim("b", "next") is None
    full = repo.node_overview()[0]
    assert full["running_count"] == full["running_slots"] == slots * 2
    assert full["cluster_running_limit"] == slots * 4
    assert full["sandbox_count"] == slots
    assert isinstance(full["sandbox_memory_used_bytes"], int)
    assert full["sandbox_memory_used_bytes"] == slots * memory
    assert full["cluster_memory_limit_bytes"] == slots * 2 * memory
    for run in running:
        if run["agent_id"] == "a0":
            repo.transition(run["run_id"], "b", "next", run["token"], "completed")
    assert repo.claim("b", "next") is None
    repo.release_sandbox("b", "next", "box0", tokens[0])
    assert not repo.sandbox_pressure("b")
    assert repo.claim("b", "next")["run_id"] == waiting["run_id"]


def test_staged_legacy_uses_only_original_shard_and_existing_volume(cluster):
    database, repo, user = cluster
    with pytest.raises(ExecutionConflict, match="workspace_migration_required"):
        repo.route_agent(user, "legacy")
    with pytest.raises(ExecutionConflict):
        repo.stage_legacy(("legacy", "missing"))
    assert repo.workspace_inventory()[0]["node_id"] is None
    assert repo.stage_legacy(("legacy",)) == repo.stage_legacy(("legacy",)) == 1
    assert repo.route_agent(user, "legacy") == "http://b"
    assert repo.requires_restored_volume("legacy")
    repo.drain("b", "first")
    with pytest.raises(ExecutionConflict):
        repo.route_agent(user, "legacy")


def test_concurrent_first_use_expansion_and_parallel_instances(cluster):
    database, repo, user = cluster
    for agent in ("personal", "second"):
        AgentRepo(database).create(agent_id=agent, user_id=user, name=agent)
    with ThreadPoolExecutor(4) as workers:
        assert set(workers.map(lambda _: repo.route_agent(user, "personal"), range(8))) == {
            "http://b"
        }
    original = repo.worker_for(user)
    repo.drain("b", "first")
    assert repo.route_agent(user, "second") == "http://c"
    repo.add_worker("a", "https://a")
    repo.register("a", "third", "worker", container_id="third")
    assert repo.worker_for(user) == original
    assert repo.worker_for(None) == "b"
    assert {
        row["agent_id"]: row["node_id"] for row in repo.workspace_inventory() if row["version"]
    } == {"personal": "b", "second": "c"}
    with pytest.raises(ExecutionConflict, match="runtime_owner_mismatch"):
        repo.runtime_grant(user + 1, "second")


def test_recovery_requires_matching_independent_evidence(cluster, tmp_path, monkeypatch):
    database, repo, user = cluster
    with pytest.raises(ExecutionConflict, match="workspace_migration_required"):
        repo.route_agent(user, "legacy")
    agent = "personal"
    AgentRepo(database).create(agent_id=agent, user_id=user, name=agent)
    assert repo.route_agent(user, agent) == "http://b"
    ThreadRepo(database).insert(
        thread_id="turn", agent_id=agent, user_id=user, channel_type="dashboard", session_key="turn"
    )
    args = {"user": user, "agent": agent, "thread": "turn", "operation": "chat", "key": "unique"}
    run = repo.submit(**args, request={"text": "hello"})
    assert repo.submit(**args, request={"text": "hello"})["run_id"] == run["run_id"]
    with pytest.raises(ExecutionConflict, match="execution_identity_conflict"):
        repo.submit(**args, request={"text": "different"})
    claimed = repo.claim("b", "first")
    assert claimed["run_id"] == run["run_id"]
    with database.transaction() as conn:
        conn.execute("UPDATE execution_nodes SET lease_until=0 WHERE node_id='b'")
    repo.expire_nodes()
    challenge = repo.freeze_workspace(agent, "c", "first")
    with pytest.raises(ExecutionConflict):
        repo.route_agent(user, agent)
    assert repo.claim("c", "first") is None
    signers = {
        key: Ed25519PrivateKey.generate()
        for key in ("external-isolation-v1", "restored-snapshot-v1")
    }
    trust = tmp_path / "trust.json"
    trust.write_text(
        json.dumps(
            {
                "cluster": challenge["cluster"],
                "machines": {"b": "machine-b", "c": "machine-c"},
                "keys": {
                    key: base64.b64encode(signer.public_key().public_bytes_raw()).decode()
                    for key, signer in signers.items()
                },
            }
        )
    )
    monkeypatch.setenv("MOSSWORK_RECOVERY_TRUST_FILE", str(trust))

    def certify(payload):
        document = {
            "payload": payload,
            "signature": base64.b64encode(
                signers[payload["kind"]].sign(wire(payload).encode())
            ).decode(),
        }
        path = tmp_path / payload["kind"]
        path.write_text(json.dumps(document))
        return path

    now = int(time.time())
    restore = {
        "kind": "restored-snapshot-v1",
        "challenge": challenge,
        "target_machine": "machine-c",
        "target_boot": "first",
        "volume_name": "mosswork_workspace_" + "a" * 24,
        "volume_agent_label": agent,
        "snapshot_id": "snapshot",
        "checkpoint_id": "checkpoint",
        "snapshot_at": now - 60,
        "verified_at": max(now, challenge["frozen_at"]),
        "archive_manifest_sha256": "a" * 64,
        "restored_manifest_sha256": "a" * 64,
        "consistency": "volume-memory-and-checkpoint",
    }
    with pytest.raises(ExecutionConflict, match="executor_stop_unconfirmed"):
        apply_certificate(repo, certify(restore))
    external = {
        "kind": "external-isolation-v1",
        "cluster": challenge["cluster"],
        "node": "b",
        "machine": "machine-b",
        "incarnation": "first",
        "container_id": "b",
        "event_id": "power-event",
        "verified_at": now,
        "isolation": "powered-off-restart-inhibited",
    }
    assert apply_certificate(repo, certify(external))["quarantined"]
    with pytest.raises(ExecutionConflict, match="executor_fenced"):
        repo.register("b", "returned", "worker", container_id="returned")
    with pytest.raises(ExecutionConflict, match="recovery_evidence_invalid"):
        apply_certificate(repo, certify({**restore, "restored_manifest_sha256": "0" * 64}))
    damaged = certify(restore)
    damaged.write_text(damaged.read_text().replace("machine-c", "machine-d"))
    with pytest.raises(ExecutionConflict):
        apply_certificate(repo, damaged)
    assert apply_certificate(repo, certify(restore))["version"] == 2
    assert apply_certificate(repo, certify(restore))["version"] == 2
    assert repo.route_agent(user, agent) == "http://c"
    assert repo.requires_restored_volume(agent)
    assert repo.reconciliation(run["run_id"])["run"]["state"] == "unknown"
    with pytest.raises(ExecutionConflict):
        repo.append(run["run_id"], "b", "first", claimed["token"], key="late", payload={})


@pytest.mark.parametrize("begun", [False, True])
def test_worker_loss_before_and_after_durable_start(cluster, begun):
    database, repo, user = cluster
    AgentRepo(database).create(
        agent_id="created", name="Created", user_id=user, creation_executor=("c", "first")
    )
    assert repo.route_agent(user, "created") == "http://c"
    ThreadRepo(database).insert(
        thread_id="turn",
        agent_id="created",
        user_id=user,
        channel_type="dashboard",
        session_key="turn",
    )
    run = repo.submit(
        user=user, agent="created", thread="turn", operation="chat", key="same", request={}
    )
    first = repo.claim("c", "first", guarded=True)
    assert first["guarded_claim"]
    if begun:
        repo.begin_claim(run["run_id"], "c", "first", first["token"])
    repo.record_stop("c", "first", {"container_id": "c", "running": False, "finished_at": "now"})
    with pytest.raises(ExecutionConflict):
        repo.begin_claim(run["run_id"], "c", "first", first["token"])
    repo.register("c", "second", "worker", container_id="replacement")
    assert repo.reconciliation(run["run_id"])["run"]["state"] == ("unknown" if begun else "queued")
    if begun:
        assert repo.claim("c", "second", guarded=True) is None
    else:
        replacement = repo.claim("c", "second", guarded=True)
        assert replacement["run_id"] == run["run_id"]
        repo.begin_claim(run["run_id"], "c", "second", replacement["token"])


async def test_tool_receipt_precedes_effect_and_survives_worker_loss(cluster):
    import hashlib
    from types import SimpleNamespace

    from octop.infra.agents.middleware.execution_budget import ExecutionToolReceiptMiddleware
    from octop.infra.execution.service import ActiveExecution, ExecutionService, current_execution

    database, repo, user = cluster
    AgentRepo(database).create(
        agent_id="expert", name="Expert", user_id=user, creation_executor=("c", "first")
    )
    ThreadRepo(database).insert(
        thread_id="turn",
        agent_id="expert",
        user_id=user,
        channel_type="dashboard",
        session_key="turn",
    )
    run_id = repo.submit(
        user=user, agent="expert", thread="turn", operation="chat", key="same", request={}
    )["run_id"]
    claim = repo.claim("c", "first", guarded=True)
    repo.begin_claim(run_id, "c", "first", claim["token"])
    service = ExecutionService(repo, node="c", incarnation="first", role="worker")
    active = ActiveExecution(service, claim)
    context = current_execution.set(active)
    middleware = ExecutionToolReceiptMiddleware()
    request = SimpleNamespace(
        tool_call={"id": "good", "name": "execute", "args": {"path": "report"}}
    )
    effects = []

    async def execute(call):
        identity = call.tool_call["id"]
        (pending,) = repo.reconciliation(run_id)["tools"]
        assert pending["operation_id"] == "harness:" + identity
        assert pending["tool_name"] == "execute"
        assert pending["arguments_sha256"] == hashlib.sha256(b'{"path":"report"}').hexdigest()
        effects.append(identity)
        if identity == "interrupted":
            raise OSError("lost response after effect")
        return "saved"

    try:
        assert await middleware.awrap_tool_call(request, execute) == "saved"
        assert repo.reconciliation(run_id)["tools"] == []
        with pytest.raises(ExecutionConflict, match="tool_result_unconfirmed"):
            await middleware.awrap_tool_call(request, execute)
        request.tool_call["id"] = "interrupted"
        with pytest.raises(OSError):
            await middleware.awrap_tool_call(request, execute)
        repo.record_stop(
            "c", "first", {"container_id": "c", "running": False, "finished_at": "now"}
        )
        assert repo.reconciliation(run_id)["run"]["state"] == "unknown"
        with pytest.raises(ExecutionConflict):
            repo.finish_harness_tool(*active.fence, "harness:interrupted")
        evidence = {"reason": "Read back the file on the stopped volume", "tools": {}}
        with pytest.raises(ExecutionConflict, match="reconciliation_incomplete"):
            repo.reconcile(run_id, outcome="failed", evidence=evidence)
        evidence["tools"]["harness:interrupted"] = {"lines": 1}
        repo.reconcile(run_id, outcome="failed", evidence=evidence)
        assert effects == ["good", "interrupted"]
        assert repo.reconciliation(run_id)["run"]["state"] == "failed"
    finally:
        current_execution.reset(context)
        await service.io.drain()
