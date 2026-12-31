"""Admission races, Docker uncertainty and verified release of sandbox RAM."""

import json
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from docker.errors import NotFound
from starlette.requests import Request
from tests.support.product_schema import SCHEMA_HEAD
from tests.unit.db.test_execution import seed_execution

from octop.infra.backend import isolation
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.execution import ExecutionConflict, ExecutionRepo
from octop.infra.db.repos.settings import SettingsRepo
from octop.infra.execution.capacity import capacity_snapshot
from octop.infra.execution.profiles import memory_bytes
from octop.infra.execution.stop_verifier import confirm_container_stopped

MEMORY = 256 * 1024**2


@pytest.fixture
def budget(tmp_path):
    pool = SqlitePool(tmp_path / "budget.db")
    run_migrations(pool)
    ExecutionRepo(pool).configure_sandbox_budget(total=2 * MEMORY, sandbox=MEMORY)
    repo, user = seed_execution(pool)
    yield pool, repo, user
    isolation.clear_execution_tracking()
    pool.close()


def reserve(repo, name, node="worker", boot="boot1"):
    return repo.reserve_sandbox(node, boot, "expert", name, MEMORY)


def test_atomic_global_limit_duplicate_reservations_and_generation_fence(budget):
    _, repo, _ = budget
    with ThreadPoolExecutor(max_workers=8) as workers:
        results = list(workers.map(lambda n: reserve(repo, str(n)), range(16)))
    assert sum(token is not None for token in results) == 2
    assert repo.sandbox_budget()["used_bytes"] == 2 * MEMORY
    assert repo.sandbox_pressure()
    name = str(next(i for i, token in enumerate(results) if token))
    token = results[int(name)]
    assert reserve(repo, name) == token
    repo.release_sandbox("worker", "boot1", name, "stale-token")
    assert repo.sandbox_budget()["used_bytes"] == 2 * MEMORY
    repo.release_sandbox("worker", "boot1", name, token)
    assert not repo.sandbox_pressure()
    replacement = reserve(repo, name)
    assert replacement and replacement != token
    repo.release_sandbox("worker", "boot1", name, token)
    assert repo.sandbox_budget()["used_bytes"] == 2 * MEMORY


def test_capacity_uses_each_worker_limit_and_committed_rejection_reason(budget):
    pool, repo, _ = budget
    SettingsRepo(pool).set("execution.mode", "distributed-v1")
    repo.enable_placements()
    repo.register("worker", "boot1", "worker", sandbox_slots=1)
    repo.register("worker2", "boot2", "worker", sandbox_slots=4, sandbox_memory_bytes=2 * MEMORY)
    snapshot = capacity_snapshot(repo)
    assert snapshot.shared_budget.remaining_bytes == 2 * MEMORY
    assert [node.new_sandbox_estimate for node in snapshot.nodes] == [1, 1]
    assert snapshot.additional_sandbox_limit == 1

    token = repo.reserve_sandbox("worker", "boot1", "", "first", MEMORY)
    assert token
    assert repo.reserve_sandbox_with_reason("worker", "boot1", "", "second", MEMORY) == (
        None,
        "node_slots_full",
    )
    assert repo.reserve_sandbox_with_reason("worker2", "boot2", "", "second", 2 * MEMORY) == (
        None,
        "shared_memory_full",
    )
    assert repo.reserve_sandbox("worker", "boot1", "", "first", MEMORY) == token
    snapshot = capacity_snapshot(repo)
    assert snapshot.shared_budget.reserved_bytes == MEMORY
    assert [node.new_sandbox_estimate for node in snapshot.nodes] == [0, 0]
    assert snapshot.additional_sandbox_limit == 0
    repo.release_sandbox("worker", "boot1", "first", token)
    assert repo.reserve_sandbox("worker2", "boot2", "", "second", 2 * MEMORY)


def test_third_expert_needs_a_released_slot_even_with_spare_memory(tmp_path):
    pool = SqlitePool(tmp_path / "slots.db")
    try:
        run_migrations(pool)
        repo = ExecutionRepo(pool)
        repo.configure_sandbox_budget(total=3 * MEMORY, sandbox=MEMORY)
        SettingsRepo(pool).set("execution.mode", "distributed-v1")
        repo.enable_placements()
        repo.register("worker", "boot", "worker", sandbox_slots=2, tasks_per_sandbox=3)
        first = repo.reserve_sandbox("worker", "boot", "a", "first", MEMORY)
        assert first
        assert repo.reserve_sandbox("worker", "boot", "a", "first", MEMORY) == first
        assert repo.reserve_sandbox("worker", "boot", "b", "second", MEMORY)
        assert repo.reserve_sandbox_with_reason("worker", "boot", "c", "third", MEMORY) == (
            None,
            "node_slots_full",
        )
        snapshot = capacity_snapshot(repo, include_experts=True)
        assert snapshot.additional_sandbox_limit == 0
        assert snapshot.shared_budget.remaining_bytes == MEMORY
        assert [entry.agent_id for entry in snapshot.nodes[0].occupants] == ["a", "b"]
        repo.release_sandbox("worker", "boot", "first", first)
        assert repo.reserve_sandbox("worker", "boot", "c", "third", MEMORY)
        snapshot = capacity_snapshot(repo, include_experts=True)
        assert [entry.agent_id for entry in snapshot.nodes[0].occupants] == ["b", "c"]
    finally:
        pool.close()


def test_capacity_counts_each_reservation_once_even_after_lease_expiry(budget):
    pool, repo, _ = budget
    SettingsRepo(pool).set("execution.mode", "distributed-v1")
    assert reserve(repo, "one")
    token = reserve(repo, "two")
    assert token
    with pool.transaction() as conn:
        conn.execute("UPDATE execution_nodes SET lease_until=0 WHERE node_id='worker'")
    snapshot = capacity_snapshot(repo, include_experts=True)
    first, second = snapshot.nodes
    assert first.state == "suspect"
    assert first.new_sandbox_estimate is None
    assert first.reserved_slots == len(first.occupants) == 2
    assert [entry.name for entry in first.occupants] == ["Expert", "Expert"]
    assert {entry.container_name for entry in first.occupants} == {"one", "two"}
    assert repo.agent_container_counts(["expert"]) == {"expert": 2}
    assert repo.agent_container_counts(["other"]) == {}
    assert second.occupants == []
    assert snapshot.additional_sandbox_limit == 0
    repo.release_sandbox("worker", "boot1", "two", token)
    assert capacity_snapshot(repo).additional_sandbox_limit == 1


def test_expiry_never_releases_memory_and_cold_configuration_requires_stop(budget):
    pool, repo, _ = budget
    reserve(repo, "one")
    reserve(repo, "two", "worker2", "boot2")
    with pool.transaction() as conn:
        conn.execute("UPDATE execution_nodes SET lease_until=0 WHERE node_id='worker'")
    repo.expire_nodes()
    assert reserve(repo, "three", "worker2", "boot2") is None
    with pytest.raises(ExecutionConflict, match="fenced"):
        reserve(repo, "one")
    with pytest.raises(ExecutionConflict, match="stop_unconfirmed"):
        repo.configure_sandbox_budget(total=3 * MEMORY, sandbox=MEMORY)
    with pytest.raises(ExecutionConflict, match="workspace_stop_unconfirmed"):
        repo.record_stop(
            "worker",
            "boot1",
            {"container_id": "container1", "running": False, "finished_at": "proof"},
        )
    assert repo.sandbox_budget()["used_bytes"] == 2 * MEMORY


def test_v29_repair_is_idempotent_and_preserves_live_reservations(budget):
    pool, repo, _ = budget
    token = reserve(repo, "one")
    run_migrations(pool)
    assert reserve(repo, "one") == token
    assert repo.sandbox_budget()["limit_bytes"] == 2 * MEMORY
    with pool.transaction() as conn:
        conn.execute("DROP TABLE execution_sandboxes")
        conn.execute("DROP TABLE execution_sandbox_budget")
    run_migrations(pool)
    run_migrations(pool)
    assert repo.sandbox_budget()["limit_bytes"] == 0
    with pool.connect() as conn:
        assert conn.execute("SELECT version FROM _schema_version").fetchone()[0] == SCHEMA_HEAD


def test_new_stop_verifier_can_confirm_old_workers_before_schema_repair(budget):
    pool, repo, _ = budget
    with pool.transaction() as conn:
        conn.execute("DROP TABLE execution_sandboxes")
        conn.execute("DROP TABLE execution_sandbox_budget")
    worker = {
        "Id": "container1",
        "Config": {"Labels": {"org.mosswork.node": "worker", "org.mosswork.incarnation": "boot1"}},
        "State": {"Running": False, "Restarting": False, "FinishedAt": "verified"},
    }
    docker = SimpleNamespace(
        api=SimpleNamespace(inspect_container=lambda _: worker, containers=lambda **kwargs: [])
    )
    confirm_container_stopped(repo, docker, "worker", "boot1")
    assert repo.node("worker")["state"] == "stopped"
    run_migrations(pool)
    assert repo.sandbox_budget()["used_bytes"] == 0


@pytest.mark.parametrize(
    "value,expected", [("256m", MEMORY), ("1G", 1024**3), ("8192k", 8 * 1024**2), ("1024", 1024)]
)
def test_memory_size_units(value, expected):
    assert memory_bytes(value) == expected


@pytest.mark.parametrize("value", ["", "0", "-1g", "0.5g", "1gb", "2t", "unlimited"])
def test_invalid_memory_sizes(value):
    with pytest.raises(ValueError):
        memory_bytes(value)


class Container:
    def __init__(self, docker, options):
        self.docker, self.options = docker, options
        self.name = self.id = options["name"]
        self.status = "created"
        self.attrs = {
            "Id": self.id,
            "Mounts": [{"Name": volume, "Type": "volume"} for volume in options["volumes"]],
            "Config": {"Labels": options["labels"], "User": options["user"]},
            "HostConfig": {
                "ReadonlyRootfs": True,
                "NetworkMode": options["network_mode"],
                "Memory": options["mem_limit"],
                "MemorySwap": options["memswap_limit"],
                "NanoCpus": options["nano_cpus"],
                "PidsLimit": options["pids_limit"],
                "CapDrop": ["ALL"],
                "SecurityOpt": ["no-new-privileges:true"],
                "Binds": [
                    f"{src}:{mount['bind']}:{mount['mode']}"
                    for src, mount in options["volumes"].items()
                ],
            },
            "State": {
                "Running": False,
                "Paused": False,
                "Restarting": False,
                "Status": "created",
                "FinishedAt": "0001-01-01",
            },
        }

    def reload(self):
        pass

    def start(self):
        if self.docker.fail_start == "unknown" and not self.name.endswith("_init"):
            raise TimeoutError("start response lost")
        self.status = "running"
        self.attrs["NetworkSettings"] = {"Networks": {self.options["network_mode"]: {}}}
        self.attrs["State"].update(Running=True, Status="running")
        running = sum(
            c.options["mem_limit"] for c in self.docker.items.values() if c.status == "running"
        )
        assert running <= self.docker.repo.sandbox_budget()["used_bytes"] <= 2 * MEMORY
        if self.docker.fail_start == ("init" if self.name.endswith("_init") else "runtime"):
            raise TimeoutError("start response lost")

    def stop(self, **kwargs):
        if self.docker.fail_stop:
            raise TimeoutError("stop response lost")
        self.status = "exited"
        self.attrs["State"].update(Running=False, Status="exited", FinishedAt="verified")

    def wait(self, **kwargs):
        self.stop()
        return {"StatusCode": 0}

    def exec_run(self, *args, **kwargs):
        return SimpleNamespace(exit_code=0, output=b"")


@pytest.fixture
def docker(budget, monkeypatch):
    _, repo, _ = budget
    fake = SimpleNamespace(items={}, repo=repo, fail_start=False, fail_stop=False, close=Mock())
    fake.info = Mock(return_value={"MemoryLimit": True, "SwapLimit": True})

    def get(name):
        if name not in fake.items:
            raise NotFound("no such container")
        return fake.items[name]

    def create(**options):
        assert options["name"] not in fake.items
        container = Container(fake, options)
        fake.items[container.name] = container
        return container

    fake.containers = SimpleNamespace(get=get, create=create)
    fake.volumes = SimpleNamespace(
        get=lambda _: SimpleNamespace(attrs={"Labels": {"mosswork.agent.id": "expert"}})
    )

    def containers(*, filters, **kwargs):
        if "volume" not in filters:
            return []
        volume = filters["volume"]
        return [
            {
                "Id": c.id,
                "Names": ["/" + c.name],
                "State": c.status,
                "Mounts": [
                    {"Name": volume, "RW": c.options["volumes"][volume]["mode"].startswith("rw")}
                ],
            }
            for c in fake.items.values()
            if volume in c.options["volumes"]
        ]

    fake.api = SimpleNamespace(
        inspect_container=lambda name: get(name).attrs, containers=containers
    )
    monkeypatch.setattr("docker.from_env", Mock(return_value=fake))
    monkeypatch.setattr(
        "moss_harness.backends.docker_sandbox.ensure_docker_image", lambda *args, **kwargs: None
    )
    isolation.configure_execution_tracking(repo, "worker", "boot1")
    return fake


def backend(suffix="", **spec):
    return isolation.create_isolated_backend(
        {
            "image": "test:image",
            "agent_id": "expert",
            "workspace_path": "/workspace",
            "volume": "volume" + suffix,
            **spec,
        },
        managed_lifecycle=True,
    )


@pytest.mark.parametrize("mode", ["none", "bridge"])
def test_monolith_suspends_idle_container_and_wakes_same_handle(docker, monkeypatch, mode):
    from time import monotonic

    isolation.clear_execution_tracking()
    monkeypatch.setenv("MOSSWORK_SANDBOX_MEMORY", "256m")
    docker.repo.sandbox_budget = Mock(return_value={"used_bytes": 2 * MEMORY})
    monkeypatch.setenv("MOSSWORK_AGENT_ISOLATION", "docker")
    monkeypatch.setenv("MOSSWORK_SANDBOX_NETWORK", mode)
    handle = backend(network_mode=mode)
    box = handle._container
    box.top = Mock(return_value={"Processes": [["1", "sleep"]]})
    assert not handle.suspend_idle(monotonic() - 300)
    with handle._workspace_io():
        assert not handle.suspend_idle(monotonic())
    box.top.return_value["Processes"].append(["2", "python"])
    assert not handle.suspend_idle(monotonic())
    box.top.return_value["Processes"].pop()
    assert handle.suspend_idle(monotonic())
    assert not handle._closed and box.status == "exited"
    assert not handle.suspend_idle(monotonic())
    handle.download_files([])
    assert box.status == "running" and handle._container is box
    assert set(box.attrs["NetworkSettings"]["Networks"]) == {mode}
    assert not handle.suspend_idle(monotonic() - 300)
    handle.release()


def test_worker_suspension_remains_owned_by_shards(docker):
    handle = backend()
    assert not handle.suspend_idle(float("inf"))
    assert handle._container.status == "running"
    handle.release()


def test_network_policy_transition_and_readonly(docker, monkeypatch):
    monkeypatch.setenv("MOSSWORK_AGENT_ISOLATION", "docker")
    monkeypatch.setenv("MOSSWORK_SANDBOX_NETWORK", " BrIdGe ")
    offline = backend()
    assert not offline._allow_network
    old = offline._container
    assert old.options["network_mode"] == "none"
    offline._workspace_dotenv = Mock(return_value={"MOSSWORK_SANDBOX_NETWORK": "bridge"})
    offline._resolve_execute_env()
    assert not offline._allow_network and old.attrs["HostConfig"]["NetworkMode"] == "none"
    with pytest.raises(ExecutionConflict, match="workspace_stop_unconfirmed"):
        backend(network_mode="bridge")
    assert docker.repo.sandbox_budget()["used_bytes"] == MEMORY
    offline.release()
    online = backend(network_mode="bridge")
    box = online._container
    assert online._allow_network and box is not old
    assert box.options["volumes"] == old.options["volumes"]
    assert box.options["network_mode"] == "bridge"
    assert box.options["user"] == "1000:1000"
    assert box.options["read_only"] and box.options["cap_drop"] == ["ALL"]
    assert box.options["security_opt"] == ["no-new-privileges:true"]
    assert not box.options["use_config_proxy"]
    init = docker.items[box.name + "_init"]
    assert init.options["network_mode"] == "none" and not init.options["use_config_proxy"]
    reader = backend(network_mode="bridge", read_only_workspace=True)
    assert not reader._allow_network
    assert reader._container.options["network_mode"] == "none"
    assert reader._container.name + "_init" not in docker.items
    online.release()
    restored = backend(network_mode="none")
    assert restored._container is old
    assert box.status == "exited" and reader._container.status == "running"
    reader.release()
    restored.release()
    assert docker.repo.sandbox_budget()["used_bytes"] == 0


@pytest.mark.parametrize("mode", ["none", "bridge"])
def test_mismatched_network_is_rejected_on_lookup_and_cached_io(docker, monkeypatch, mode):
    monkeypatch.setenv("MOSSWORK_AGENT_ISOLATION", "docker")
    monkeypatch.setenv("MOSSWORK_SANDBOX_NETWORK", mode)
    handle = backend(network_mode=mode)
    box = handle._container
    box.attrs["NetworkSettings"]["Networks"]["extra"] = {}
    with pytest.raises(RuntimeError, match="network policy"):
        backend(network_mode=mode)
    with pytest.raises(RuntimeError, match="network policy"):
        handle.execute("unexpected")
    box.stop()
    box.attrs.pop("NetworkSettings")
    box.attrs["HostConfig"]["NetworkMode"] = "host"
    with pytest.raises(RuntimeError, match="network policy"):
        handle.download_files([])
    assert box.status == "exited"
    box.attrs["HostConfig"]["NetworkMode"] = mode
    handle.download_files([])
    assert box.status == "running"
    handle.release()


def test_networked_initializer_is_never_reused(docker):
    handle = backend()
    handle.release()
    del docker.items[handle._container.name]
    helper = docker.items[handle._container.name + "_init"]
    helper.attrs["HostConfig"]["NetworkMode"] = "bridge"
    with pytest.raises(RuntimeError, match="network policy"):
        backend()
    assert helper.status == "exited"


def test_untrusted_bridge_spec_is_denied_before_docker(docker, monkeypatch):
    monkeypatch.setenv("MOSSWORK_AGENT_ISOLATION", "docker")
    monkeypatch.delenv("MOSSWORK_SANDBOX_NETWORK", raising=False)
    with pytest.raises(ValueError, match="MOSSWORK_SANDBOX_NETWORK"):
        backend(network_mode="bridge")
    assert not docker.items
    assert docker.repo.sandbox_budget()["used_bytes"] == 0


def test_unconfirmed_writer_blocks_mode_change(docker, monkeypatch):
    monkeypatch.setenv("MOSSWORK_AGENT_ISOLATION", "docker")
    monkeypatch.setenv("MOSSWORK_SANDBOX_NETWORK", "bridge")
    docker.fail_start = "unknown"
    with pytest.raises(TimeoutError):
        backend()
    docker.fail_start = False
    with pytest.raises(ExecutionConflict, match="workspace_stop_unconfirmed"):
        backend(network_mode="bridge")
    assert len(docker.items) == 2
    assert docker.repo.sandbox_budget()["used_bytes"] == MEMORY
    backend().release()


def test_missing_registered_volume_is_not_recreated(docker):
    docker.volumes.get = Mock(side_effect=NotFound("volume"))
    docker.volumes.create = Mock()
    docker.repo.requires_restored_volume = Mock(return_value=True)
    with pytest.raises(ExecutionConflict, match="workspace_volume_missing"):
        backend()
    docker.volumes.create.assert_not_called()
    assert not docker.items


@pytest.mark.parametrize(
    "cpus,pids", [(None, None), (1_500_000_000, None), (None, 256), (750_000_000, 192)]
)
def test_sandbox_limits_apply_independently_and_reset_with_volume(docker, monkeypatch, cpus, pids):
    for key, value in (("NANO_CPUS", cpus), ("PIDS_LIMIT", pids)):
        name = "MOSSWORK_NODE_SANDBOX_" + key
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, str(value))
    handle = backend()
    main = handle._container
    init = docker.items[main.name + "_init"]
    assert main.attrs["HostConfig"]["NanoCpus"] == (cpus or 1_000_000_000)
    assert main.attrs["HostConfig"]["PidsLimit"] == (pids or 128)
    assert init.attrs["HostConfig"]["NanoCpus"] == (cpus or 1_000_000_000)
    assert init.attrs["HostConfig"]["PidsLimit"] == 16
    handle.hibernate()
    monkeypatch.delenv("MOSSWORK_NODE_SANDBOX_NANO_CPUS", raising=False)
    monkeypatch.delenv("MOSSWORK_NODE_SANDBOX_PIDS_LIMIT", raising=False)
    restored = backend()
    assert restored._container.attrs["HostConfig"]["NanoCpus"] == 1_000_000_000
    assert restored._container.attrs["HostConfig"]["PidsLimit"] == 128
    assert restored._container.options["volumes"] == main.options["volumes"]
    assert (restored._container is main) == (not cpus and not pids)
    restored.hibernate()


@pytest.mark.parametrize("key", ["NanoCpus", "PidsLimit"])
@pytest.mark.parametrize("initializer", [True, False])
def test_refuse_changed_docker_limits_on_reuse(docker, key, initializer):
    handle = backend()
    handle.hibernate()
    name = handle._container.name
    if initializer:
        del docker.items[name]
        name += "_init"
    docker.items[name].attrs["HostConfig"][key] = 0
    with pytest.raises(RuntimeError, match=key):
        backend()
    assert docker.items[name].status == "exited"


def test_docker_initialization_reuse_hibernation_and_resume_share_budget(budget, docker):
    _, repo, _ = budget
    first = backend()
    again = backend()
    assert first._container is again._container
    assert repo.sandbox_budget()["used_bytes"] == MEMORY
    first.close()  # Harness reload does not own the cached backend's lifecycle.
    assert first._container.status == "running"
    first.hibernate()
    assert repo.sandbox_budget()["used_bytes"] == 0
    restarted = backend()
    assert restarted._container is first._container
    assert restarted._budget_token != first._budget_token
    first.hibernate()  # A stale closed handle cannot stop a new incarnation.
    assert restarted._container.status == "running"
    restarted.release()
    assert repo.sandbox_budget()["used_bytes"] == 0


@pytest.mark.parametrize("missing", ["MemoryLimit", "SwapLimit"])
@pytest.mark.parametrize("reported", [False, None])
def test_unsupported_engine_rejected_before_reservation_or_creation(
    budget, docker, missing, reported
):
    _, repo, _ = budget
    info = {"MemoryLimit": True, "SwapLimit": True}
    if reported is None:
        del info[missing]
    else:
        info[missing] = reported
    docker.info.return_value = info
    with pytest.raises(RuntimeError, match="MemoryLimit=true and SwapLimit=true"):
        backend()
    assert not docker.items
    assert repo.sandbox_budget()["used_bytes"] == 0


@pytest.mark.parametrize("initializer", [True, False])
def test_normalized_swap_limit_blocks_first_start(docker, monkeypatch, initializer):
    create = docker.containers.create

    def normalize_swap(**options):
        container = create(**options)
        if container.name.endswith("_init") == initializer:
            container.attrs["HostConfig"]["MemorySwap"] = -1
        return container

    monkeypatch.setattr(docker.containers, "create", normalize_swap)
    with pytest.raises(RuntimeError, match="MemorySwap=-1"):
        backend()
    assert all(
        item.status == "created"
        for item in docker.items.values()
        if item.name.endswith("_init") == initializer
    )


def test_rejects_idle_sandbox_with_unlimited_swap_before_reserving(budget, docker):
    _, repo, _ = budget
    sandbox = backend()
    sandbox.hibernate()
    sandbox._container.attrs["HostConfig"]["MemorySwap"] = -1
    with pytest.raises(RuntimeError, match="MemorySwap=-1"):
        backend()
    assert sandbox._container.status == "exited"
    assert repo.sandbox_budget()["used_bytes"] == 0


@pytest.mark.parametrize("stage", ["init", "runtime"])
def test_lost_start_response_reuses_confirmed_container_and_releases_idle(budget, docker, stage):
    _, repo, _ = budget
    docker.fail_start = stage
    recovered = backend()
    assert len(docker.items) == 2
    assert recovered._container.status == "running"
    assert repo.sandbox_budget()["used_bytes"] == MEMORY
    recovered.hibernate(idle=True)
    assert repo.sandbox_budget()["used_bytes"] == 0


def test_denial_starts_no_container_and_uncertain_start_keeps_reservation(budget, docker):
    _, repo, _ = budget
    reserve(repo, "other", "worker2", "boot2")
    docker.fail_start = "unknown"
    with pytest.raises(TimeoutError, match="start response lost"):
        backend()
    assert repo.sandbox_budget()["used_bytes"] == 2 * MEMORY
    before = len(docker.items)
    with pytest.raises(ExecutionConflict, match="sandbox_memory_exhausted"):
        backend("second")
    assert len(docker.items) == before
    assert repo.sandbox_pressure()
    docker.fail_start = False
    recovered = backend()
    docker.fail_stop = True
    with pytest.raises(TimeoutError):
        recovered.hibernate()
    assert repo.sandbox_budget()["used_bytes"] == 2 * MEMORY
    docker.fail_stop = False
    recovered.hibernate()
    assert repo.sandbox_budget()["used_bytes"] == MEMORY


def test_stop_proof_includes_initializers_and_releases_only_stopped_owner(budget, docker):
    _, repo, _ = budget
    reserve(repo, "other", "worker2", "boot2")
    instance = backend()
    worker = {
        "Id": "container1",
        "Config": {"Labels": {"org.mosswork.node": "worker", "org.mosswork.incarnation": "boot1"}},
        "State": {"Running": False, "Restarting": False, "FinishedAt": "verified"},
    }
    inspect = docker.api.inspect_container
    docker.api.inspect_container = lambda name: worker if name == "container1" else inspect(name)
    with pytest.raises(ExecutionConflict, match="workspace_stop_unconfirmed"):
        confirm_container_stopped(repo, docker, "worker", "boot1")
    instance._container.stop()
    helper = docker.items[instance._container.name + "_init"]
    helper.attrs["State"]["Running"] = True
    with pytest.raises(ExecutionConflict, match="workspace_stop_unconfirmed"):
        confirm_container_stopped(repo, docker, "worker", "boot1")
    helper.stop()
    confirm_container_stopped(repo, docker, "worker", "boot1")
    assert repo.sandbox_budget()["used_bytes"] == MEMORY
    assert repo.node("worker")["state"] == "stopped"


@pytest.mark.asyncio
@pytest.mark.parametrize("locale,part", [("zh", "沙箱总内存"), ("en", "sandbox memory budget")])
async def test_capacity_error_is_localized_and_retryable(locale, part):
    from octop.api.common.execution import execution_error_response

    request = Request({"type": "http", "headers": [(b"accept-language", locale.encode())]})
    response = await execution_error_response(
        request, ExecutionConflict("sandbox_memory_exhausted")
    )
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "5"
    error = json.loads(response.body)["error"]
    assert error["code"] == "SANDBOX_MEMORY_EXHAUSTED" and part in error["message"]


def test_source_reader_has_independent_readonly_container_and_releases_only_its_slot(
    budget, docker
):
    _, repo, _ = budget
    active = backend()
    reader = isolation.create_isolated_backend(
        {
            "image": "test:image",
            "agent_id": "expert",
            "workspace_path": "/workspace",
            "volume": "volume",
            "read_only_workspace": True,
        }
    )
    assert active._container is not reader._container
    assert reader._container.options["volumes"]["volume"]["mode"] == "ro,nocopy"
    assert repo.sandbox_budget()["used_bytes"] == 2 * MEMORY
    reader.hibernate()
    assert active._container.attrs["State"]["Running"]
    assert repo.sandbox_budget()["used_bytes"] == MEMORY
    active.hibernate()
    assert repo.sandbox_budget()["used_bytes"] == 0
