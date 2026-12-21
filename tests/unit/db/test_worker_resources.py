"""Offline Worker capacity is derived from one verified install-time resource map."""

import json
from types import SimpleNamespace

import pytest

from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.execution import ExecutionConflict, ExecutionRepo
from octop.infra.execution.roles import sync_worker_resources

NODE = "worker-a"
MEMORY = 256 * 1024**2
RESOURCE = {"sandbox_slots": 2, "tasks_per_sandbox": 2, "sandbox_memory": "256m"}


def configure(monkeypatch, workers):
    monkeypatch.setenv("MOSSWORK_WORKER_RESOURCES", json.dumps(workers))
    monkeypatch.setenv(
        "MOSSWORK_WORKER_URLS", json.dumps({node: f"http://{node}:8088" for node in workers})
    )


@pytest.fixture
def services(tmp_path, monkeypatch):
    pool = SqlitePool(tmp_path / "site.db")
    run_migrations(pool)
    repo = ExecutionRepo(pool)
    repo.configure_topology({NODE: f"http://{NODE}:8088"})
    repo.enable_placements()
    repo.configure(running=2, models=7, queued=37, user_queued=11)
    repo.configure_sandbox_budget(total=2 * MEMORY, sandbox=MEMORY)
    monkeypatch.delenv("MOSSWORK_SANDBOX_TOTAL_MEMORY", raising=False)
    monkeypatch.delenv("MOSSWORK_REVOKED_WORKERS", raising=False)
    configure(monkeypatch, {NODE: RESOURCE})
    yield SimpleNamespace(db=pool, execution_repo=repo)
    pool.close()


def register(repo, **overrides):
    spec = {
        "node": NODE,
        "incarnation": "boot",
        "role": "worker",
        "container_id": "worker-container",
        "capacity": 4,
        "sandbox_slots": 2,
        "tasks_per_sandbox": 2,
    }
    repo.register(**{**spec, **overrides})


def test_upgrade_and_reconcile_preserve_existing_independent_limits(services):
    repo = services.execution_repo
    register(repo)
    first = sync_worker_resources(services)
    assert first == {
        "previous_max_running": 2,
        "max_running": 4,
        "previous_limit_bytes": 2 * MEMORY,
        "limit_bytes": 2 * MEMORY,
    }
    assert sync_worker_resources(services) == {**first, "previous_max_running": 4}
    with services.db.connect() as conn:
        row = conn.execute(
            "SELECT max_running,max_models,max_queued,max_user_queued FROM execution_control"
        ).fetchone()
        assert tuple(row) == (4, 7, 37, 11)
        policy = json.loads(
            conn.execute(
                "SELECT value FROM settings WHERE key='execution.worker_resources'"
            ).fetchone()[0]
        )
        assert policy[NODE] == {
            **RESOURCE,
            "sandbox_memory": MEMORY,
            "sandbox_nano_cpus": 1_000_000_000,
            "sandbox_pids_limit": 128,
        }
    assert repo.node_ready(NODE, "boot")


@pytest.mark.parametrize(
    "changes,field",
    [
        ({"capacity": 3}, "capacity"),
        ({"tasks_per_sandbox": 1}, "tasks_per_sandbox"),
        ({"sandbox_slots": 1}, "sandbox_slots"),
        ({"sandbox_memory_bytes": MEMORY // 2}, "sandbox_memory"),
        ({"sandbox_nano_cpus": 2_000_000_000}, "sandbox_nano_cpus"),
        ({"sandbox_pids_limit": 256}, "sandbox_pids_limit"),
    ],
)
def test_wrong_registration_never_goes_ready(services, changes, field):
    sync_worker_resources(services)
    with pytest.raises(ExecutionConflict, match=f"worker_resource_mismatch_{field}"):
        register(services.execution_repo, **changes)
    assert services.execution_repo.node(NODE) is None


def test_online_add_is_atomic_and_idempotent(services, monkeypatch):
    repo = services.execution_repo
    bigger = {**RESOURCE, "sandbox_slots": 16}
    configure(monkeypatch, {NODE: bigger})
    assert sync_worker_resources(services)["max_running"] == 32
    register(repo, capacity=32, sandbox_slots=16)
    token = repo.reserve_sandbox(NODE, "boot", "a", "container", MEMORY)
    assert token
    configure(monkeypatch, {NODE: RESOURCE, "worker-b": bigger})
    with pytest.raises(ExecutionConflict, match="worker_reconfiguration_required"):
        sync_worker_resources(services, add_worker="worker-b")
    assert set(repo.topology()) == {NODE}
    assert repo.sandbox_budget()["limit_bytes"] == 16 * MEMORY
    configure(monkeypatch, {NODE: bigger, "worker-b": bigger})
    for _ in range(2):
        result = sync_worker_resources(services, add_worker="worker-b")
        assert result["max_running"] == 64
        assert result["limit_bytes"] == 8 * 1024**3
    assert repo.node_ready(NODE, "boot")
    assert set(repo.topology()) == {NODE, "worker-b"}
    assert repo.reserve_sandbox(NODE, "boot", "a", "container", MEMORY) == token


def test_revocation_preserves_topology_and_reauthorization_restores_capacity(services, monkeypatch):
    repo = services.execution_repo
    workers = {NODE: RESOURCE, "worker-b": RESOURCE}
    configure(monkeypatch, workers)
    sync_worker_resources(services, add_worker="worker-b")
    register(repo)
    register(repo, node="worker-b")
    monkeypatch.setenv("MOSSWORK_WORKER_RESOURCES", json.dumps({"worker-b": RESOURCE}))
    with pytest.raises(ValueError, match="invalid_worker_topology"):
        sync_worker_resources(services)
    monkeypatch.setenv("MOSSWORK_REVOKED_WORKERS", json.dumps([NODE]))
    with pytest.raises(ExecutionConflict, match="executor_stop_unconfirmed"):
        sync_worker_resources(services)
    assert repo.sandbox_budget()["limit_bytes"] == 4 * MEMORY
    repo.record_stop(
        NODE,
        "boot",
        {"container_id": "worker-container", "running": False, "finished_at": "verified"},
    )
    for _ in range(2):
        limits = sync_worker_resources(services)
        assert limits["max_running"] == 4
        assert limits["limit_bytes"] == 2 * MEMORY
    assert set(repo.topology()) == set(workers)
    assert repo.node_ready("worker-b", "boot")
    for row in repo.node_overview():
        assert row["configured_running_slots"] == row["cluster_running_limit"] == 4
        assert row["configured_memory_bytes"] == row["cluster_memory_limit_bytes"] == 2 * MEMORY
    with pytest.raises(ExecutionConflict, match="worker_resource_mismatch"):
        register(repo, incarnation="next")
    monkeypatch.setenv("MOSSWORK_REVOKED_WORKERS", json.dumps(list(workers)))
    monkeypatch.setenv("MOSSWORK_WORKER_RESOURCES", "{}")
    with pytest.raises(ValueError, match="at least one worker"):
        sync_worker_resources(services)
    assert repo.sandbox_budget()["limit_bytes"] == 2 * MEMORY
    configure(monkeypatch, workers)
    monkeypatch.setenv("MOSSWORK_REVOKED_WORKERS", "[]")
    limits = sync_worker_resources(services)
    assert limits["max_running"] == 8
    assert limits["limit_bytes"] == 4 * MEMORY
    register(repo, incarnation="next")
    assert repo.node_ready(NODE, "next")


def test_reconfigure_requires_actual_stop_not_expiration(services, monkeypatch):
    repo = services.execution_repo
    sync_worker_resources(services)
    register(repo)
    configure(monkeypatch, {NODE: {**RESOURCE, "sandbox_slots": 1, "sandbox_cpus": 1.5}})
    with pytest.raises(ExecutionConflict, match="executor_stop_unconfirmed"):
        sync_worker_resources(services, configure_worker=NODE)
    with services.db.transaction() as conn:
        conn.execute("UPDATE execution_nodes SET lease_until=0")
    repo.expire_nodes()
    with pytest.raises(ExecutionConflict, match="executor_stop_unconfirmed"):
        repo.require_worker_stopped(NODE)
    with pytest.raises(ExecutionConflict, match="executor_stop_unconfirmed"):
        sync_worker_resources(services, configure_worker=NODE)
    repo.record_stop(
        NODE,
        "boot",
        {"container_id": "worker-container", "running": False, "finished_at": "verified"},
    )
    repo.require_worker_stopped(NODE)
    with pytest.raises(ExecutionConflict, match="worker_reconfiguration_required"):
        sync_worker_resources(services)
    result = sync_worker_resources(services, configure_worker=NODE)
    assert (result["max_running"], result["limit_bytes"]) == (2, MEMORY)
    with pytest.raises(ExecutionConflict, match="worker_resource_mismatch_sandbox_nano_cpus"):
        register(repo, incarnation="new", capacity=2, sandbox_slots=1)
    register(repo, incarnation="new", capacity=2, sandbox_slots=1, sandbox_nano_cpus=1_500_000_000)


def test_compose_explicit_memory_limit_cannot_undercut_reservations(services, monkeypatch):
    repo = services.execution_repo
    sync_worker_resources(services)
    register(repo)
    token = repo.reserve_sandbox(NODE, "boot", "a", "first", MEMORY)
    assert token
    assert repo.reserve_sandbox(NODE, "boot", "b", "second", MEMORY)
    monkeypatch.setenv("MOSSWORK_SANDBOX_TOTAL_MEMORY", "256m")
    with pytest.raises(ExecutionConflict, match="sandbox_memory_exhausted"):
        sync_worker_resources(services)
    assert repo.sandbox_budget()["limit_bytes"] == 2 * MEMORY
    repo.release_sandbox(NODE, "boot", "first", token)
    assert sync_worker_resources(services)["limit_bytes"] == MEMORY
    assert not repo.reserve_sandbox(NODE, "boot", "a", "first", MEMORY)
