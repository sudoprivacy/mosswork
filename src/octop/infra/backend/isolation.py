"""Operator-enforced agent containers. User backend settings cannot weaken this policy."""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import posixpath
import tarfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from time import monotonic
from typing import Any

from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.execution.resource_metrics import SANDBOX_ACQUIRE, SANDBOX_ACQUIRE_DURATION
from octop.infra.utils.paths import PathLayout

# These tools execute in the control-plane process rather than the workspace backend.
HOST_TOOLS = frozenset(
    {"browser_use", "desktop_screenshot", "acp_runner", "read_env_file", "write_env_file"}
)

_execution_tracking: tuple[Any, str, str] | None = None
# Workspace reads and runtime startup can create separate handles concurrently.
# Bound lock storage independently of the number of users/agents.
_container_locks = tuple(threading.RLock() for _ in range(64))


def configure_execution_tracking(repo: Any, node: str, incarnation: str) -> None:
    global _execution_tracking
    _execution_tracking = (repo, node, incarnation)


def clear_execution_tracking() -> None:
    global _execution_tracking
    _execution_tracking = None


def isolation_enabled() -> bool:
    return os.environ.get("MOSSWORK_AGENT_ISOLATION", "").strip().lower() == "docker"


def parse_sandbox_network(raw: str | None) -> str:
    mode = (raw or "").strip().lower() or "none"
    if mode not in {"none", "bridge"}:
        raise ValueError("MOSSWORK_SANDBOX_NETWORK must be none or bridge")
    return mode


def deployment_sandbox_network() -> str:
    if not isolation_enabled():
        return "none"
    return parse_sandbox_network(os.environ.get("MOSSWORK_SANDBOX_NETWORK"))


class SandboxStartUnconfirmed(RuntimeError):
    pass


class SandboxNetworkMismatch(RuntimeError):
    pass


def require_sandbox_memory_limits(client: Any) -> None:
    info = client.info()
    if info.get("MemoryLimit") is not True or info.get("SwapLimit") is not True:
        raise RuntimeError(
            "Docker sandbox isolation requires MemoryLimit=true and SwapLimit=true on the worker "
            f"host (reported MemoryLimit={info.get('MemoryLimit')}, SwapLimit={info.get('SwapLimit')})"
        )


def host_mcp(spec: Any) -> bool:
    return isinstance(spec, dict) and (
        spec.get("transport") == "stdio" or bool(spec.get("command"))
    )


def isolated_config(cfg: dict[str, Any]) -> dict[str, Any]:
    return docker_workspace_config(cfg) if isolation_enabled() else cfg


def docker_workspace_config(cfg: dict[str, Any]) -> dict[str, Any]:
    """Remove host-path and host-runner overrides from a Docker expert's config."""
    out = {
        key: value
        for key, value in cfg.items()
        if key not in {"skills", "acp", "system_files_path", "backend"}
    }
    if isinstance(out.get("memory"), dict):
        out["memory"] = {key: value for key, value in out["memory"].items() if key != "backend"}
        prior = cfg["memory"].get("backend")
        if isinstance(prior, dict) and prior.get("type") == "sqlite":
            # Preserve existing SQLite histories, but never accept a host path.
            out["memory"]["backend"] = {"type": "sqlite"}
        elif isinstance(prior, dict) and prior.get("type") == "postgres":
            out["memory"]["backend"] = {"type": "postgres", "use_control_plane_dsn": True}
    return out


def workspace_volume_name(workspace: Path, instance_key: str) -> str:
    return (
        "mosswork_workspace_"
        + hashlib.sha256(f"{workspace.absolute()}:{instance_key}".encode()).hexdigest()[:24]
    )


def isolated_spec(
    paths: PathLayout,
    agent_id: str,
    workspace: Path,
    *,
    instance_key: str = "",
    network_mode: str = "none",
) -> dict[str, Any]:
    expected = paths.agents_dir / agent_id
    # Check before resolving so a symlinked workspace cannot select a sibling.
    if expected.is_symlink() or workspace.resolve() != expected.absolute():
        raise MossworkError(
            ErrorCode.WORKSPACE_ROOT_RESTRICTED,
            "isolated agents require their own canonical workspace",
        )
    image = os.environ.get("MOSSWORK_SANDBOX_IMAGE", "").strip()
    if not image:
        raise MossworkError(
            ErrorCode.WORKSPACE_OP_UNSUPPORTED, "isolated sandbox image must be configured"
        )
    return {
        "type": "docker",
        "_mosswork_isolated": True,
        "network_mode": parse_sandbox_network(network_mode),
        "image": image,
        "agent_id": agent_id,
        "workspace_path": str(expected.absolute()),
        # The database row identity prevents a deleted custom agent ID from
        # reopening a previous owner's volume when that ID is reused.
        "volume": workspace_volume_name(expected, instance_key),
    }


class ManagedWorkspaceSandbox:
    """Identifies a live backend constructed with the operator's isolation policy."""


def create_isolated_backend(
    spec: dict[str, Any],
    *,
    package_mounts: dict[str, str] | None = None,
    managed_lifecycle: bool = False,
    deployment_network: str | None = None,
) -> Any:
    """Build an isolated backend; managed handles are borrowed by harness runtimes.

    Harness reloads close the old agent after constructing its replacement
    config. Cached workspaces and config middleware still share this handle,
    so only the owning mosswork manager may release a managed backend.
    """
    from octop.infra.utils.harness_compat import require_supported_harness

    require_supported_harness()
    import docker
    from moss_harness.backends.docker_sandbox import DockerSandbox
    from requests.exceptions import ConnectionError as DockerConnectionError
    from requests.exceptions import Timeout

    from octop.infra.db.repos.execution import ExecutionConflict

    tracking = _execution_tracking
    allowed = (
        deployment_sandbox_network()
        if deployment_network is None
        else parse_sandbox_network(deployment_network)
    )
    read_only = bool(spec.get("read_only_workspace"))
    network = "none" if read_only else parse_sandbox_network(spec.get("network_mode"))
    if network == "bridge" and (allowed != "bridge" or not isolation_enabled()):
        raise ValueError("MOSSWORK_SANDBOX_NETWORK does not permit bridge")

    def stopped(container: Any) -> bool:
        container.reload()
        state = container.attrs.get("State", {})
        return all(state.get(key) is False for key in ("Running", "Paused", "Restarting"))

    def verify_network(container: Any, expected: str, operation: str) -> None:
        attrs = container.attrs
        host_mode = attrs.get("HostConfig", {}).get("NetworkMode")
        running = attrs.get("State", {}).get("Running")
        networks = (attrs.get("NetworkSettings") or {}).get("Networks") or {}
        if host_mode != expected or running is None or (running and set(networks) != {expected}):
            logging.getLogger(__name__).error(
                "sandbox network mismatch operation=%s container=%s expected=%s actual=%s networks=%s",
                operation,
                container.id,
                expected,
                host_mode,
                sorted(networks),
            )
            raise SandboxNetworkMismatch("refusing a sandbox with a different network policy")

    def verify_limits(container: Any, limit: int, pids: int) -> None:
        host = container.attrs.get("HostConfig", {})
        if host.get("Memory") != limit or host.get("MemorySwap") != limit:
            raise RuntimeError(
                f"sandbox requires Memory=MemorySwap={limit} "
                f"(reported Memory={host.get('Memory')}, MemorySwap={host.get('MemorySwap')})"
            )
        if host.get("NanoCpus") != nano_cpus or host.get("PidsLimit") != pids:
            raise RuntimeError(
                f"sandbox requires NanoCpus={nano_cpus}, PidsLimit={pids} "
                f"(reported NanoCpus={host.get('NanoCpus')}, PidsLimit={host.get('PidsLimit')})"
            )

    def start_container(container: Any, stage: str) -> None:
        started = time.monotonic()
        try:
            container.start()
        except (TimeoutError, Timeout, DockerConnectionError):
            # A lost response can follow a successful start. Never retry the start
            # or release its reservation on the strength of a transport error.
            container.reload()
            state = container.attrs.get("State", {})
            running = state.get("Running") is True and not (
                state.get("Paused") or state.get("Restarting")
            )
            if not running and not (stage == "init" and state.get("Status") == "exited"):
                raise
        finally:
            logging.getLogger(__name__).info(
                "sandbox Docker start stage=%s container=%s elapsed_ms=%d",
                stage,
                container.id,
                (time.monotonic() - started) * 1000,
            )

    class IsolatedDockerSandbox(DockerSandbox, ManagedWorkspaceSandbox):
        def __init__(self, **kwargs: Any) -> None:
            self._mosswork_run_options: dict[str, Any] = options
            self._budget_token: str | None = None
            self._active_io = 0
            self._last_io: float | None = monotonic()
            try:
                super().__init__(**kwargs)
            except BaseException:
                # Never infer that a timed-out Docker start did not happen.
                if hasattr(self, "_client"):
                    self._client.close()
                raise

        @contextmanager
        def _workspace_io(self) -> Iterator[None]:
            with self._lock:
                self._active_io += 1
            try:
                yield
            finally:
                with self._lock:
                    self._active_io -= 1
                    self._last_io = monotonic()

        def execute(self, command: str, *, timeout: int | None = None) -> Any:
            with self._workspace_io():
                return super().execute(command, timeout=timeout)

        def upload_files(self, files: list[tuple[str, bytes]]) -> Any:
            with self._workspace_io():
                return super().upload_files(files)

        def download_files(self, paths: list[str]) -> Any:
            with self._workspace_io():
                return super().download_files(paths)

        def suspend_idle(self, before: float) -> bool:
            """Keep the monolith's handle open. DockerSandbox wakes it on the next I/O."""
            with self._lock, container_lock:
                if (
                    tracking is not None
                    or self._closed
                    or self._active_io
                    or self._last_io is None
                    or self._last_io > before
                ):
                    return False
                self._container.reload()
                if self._container.status != "running":
                    return False
                processes = self._container.top(ps_args="-eo pid,comm").get("Processes") or []
                if len(processes) != 1 or processes[0][-1] != "sleep":
                    self._last_io = monotonic()
                    return False
                self._container.stop(timeout=0)
                if not stopped(self._container):
                    raise RuntimeError("sandbox stop unconfirmed")
                self._last_io = None
                return True

        def close(self) -> None:
            if not managed_lifecycle:
                super().close()

        def release(self) -> None:
            """Release RAM when the manager drops its last handle; retain the volume."""
            self.hibernate()

        def hibernate(self, *, idle: bool = False) -> None:
            """Stop the private container before dropping its handle; keep the volume."""
            with self._lock, container_lock:
                if self._closed:
                    return
                # A completed read-only view has no task to drain. Its PID 1
                # may ignore SIGTERM; do not add ten seconds to every source read.
                self._container.stop(timeout=0 if idle or spec.get("read_only_workspace") else 10)
                if not stopped(self._container):
                    raise RuntimeError("sandbox stop unconfirmed")
                helper = self._init_container()
                if helper is not None and not stopped(helper):
                    raise RuntimeError("sandbox initialization stop unconfirmed")
                if tracking is not None and self._budget_token is not None:
                    repo, node, incarnation = tracking
                    repo.release_sandbox(node, incarnation, name, self._budget_token)
                super().close()
                self._client.close()

        def _reserve(self) -> None:
            if self._closed:
                raise RuntimeError("sandbox handle is closed")
            if tracking is not None:
                repo, node, incarnation = tracking
                self._budget_token, reason = repo.reserve_sandbox_with_reason(
                    node, incarnation, spec["agent_id"], name, memory, volume=spec["volume"]
                )
                if self._budget_token is None:
                    self._rejection_reason = reason
                    raise ExecutionConflict("sandbox_memory_exhausted")

        def _track(self, container: Any) -> None:
            if tracking is not None:
                repo, node, incarnation = tracking
                repo.track_workspace(node, incarnation, spec["agent_id"], container.id)

        def _check_writers(self, current: Any = None) -> None:
            if read_only:
                return
            pending: set[str] = set()
            if tracking is not None:
                repo, node, incarnation = tracking
                pending = {
                    row["container_name"]
                    for row in repo.sandboxes(node, incarnation)
                    if row["agent_id"] == spec["agent_id"] and row["container_name"] != name
                }
            # A policy change changes the name, but must never create a second writer.
            for other in self._client.api.containers(all=True, filters={"volume": spec["volume"]}):
                if current is not None and other["Id"] == current.id:
                    continue
                matches = [m for m in other["Mounts"] if m.get("Name") == spec["volume"]]
                if matches and all(m.get("RW") is False for m in matches):
                    pending.difference_update(n.lstrip("/") for n in other.get("Names", []))
                elif other.get("State") != "exited":
                    raise ExecutionConflict("workspace_stop_unconfirmed")
            for reserved in pending:
                # A lost response can leave an invisible writer. Only a confirmed
                # different volume (e.g. a recreated agent ID) is independent.
                try:
                    other = self._client.api.inspect_container(reserved)
                except self._docker.errors.NotFound:
                    raise ExecutionConflict("workspace_stop_unconfirmed") from None
                volumes = {m["Name"] for m in other.get("Mounts", []) if m.get("Type") == "volume"}
                if not volumes or spec["volume"] in volumes:
                    raise ExecutionConflict("workspace_stop_unconfirmed")

        def _rebind_if_missing(self) -> None:
            # The harness fast path otherwise trusts running and uninspectable containers.
            with self._lock, container_lock:
                if self._closed:
                    raise RuntimeError("sandbox handle is closed")
                self._container.reload()
                verify_network(self._container, network, "cached")
                if self._container.status != "running":
                    self._ensure_running(self._container)

        def _acquire_container(self) -> Any:
            # Override harness orphan/recreate fallback: an uncertain start must
            # never create another container against the same reservation.
            with self._lock, container_lock:
                started = monotonic()
                self._acquire_operation = "unknown"
                self._rejection_reason: str | None = None
                result, reason = "error", "runtime_error"
                try:
                    require_sandbox_memory_limits(self._client)
                    self._acquire_operation = "lookup"
                    existing = self._get_named_container(name)
                    self._reused = existing is not None
                    if existing is None:
                        self._acquire_operation = "create"
                        self._check_writers()
                        self._reserve()
                        container = self._create_container()
                    else:
                        self._ensure_running(existing, acquisition=True)
                        container = existing
                    result, reason = "success", "none"
                    return container
                except (Timeout, TimeoutError, DockerConnectionError, SandboxStartUnconfirmed):
                    result, reason = "unknown", "docker_unconfirmed"
                    raise
                except ExecutionConflict:
                    if self._rejection_reason is not None:
                        result, reason = "rejected", self._rejection_reason
                    raise
                finally:
                    if result != "success":
                        logging.getLogger(__name__).warning(
                            "sandbox acquisition operation=%s name=%s expected=%s result=%s reason=%s",
                            self._acquire_operation,
                            name,
                            network,
                            result,
                            reason,
                        )
                    SANDBOX_ACQUIRE.labels(self._acquire_operation, result, reason).inc()
                    SANDBOX_ACQUIRE_DURATION.labels(self._acquire_operation).observe(
                        monotonic() - started
                    )

        def _ensure_running(self, container: Any, *, acquisition: bool = False) -> bool:
            with self._lock, container_lock:
                container.reload()
                state = container.attrs.get("State", {})
                if acquisition:
                    self._acquire_operation = "reuse" if state.get("Running") is True else "wake"
                verify_network(container, network, "reuse" if state.get("Running") else "wake")
                verify_limits(container, memory, pids_limit)
                self._check_writers(container)
                self._reserve()
                self._track(container)
                if state.get("Running") is not True:
                    start_container(container, "runtime")
                    container.reload()
                    verify_network(container, network, "started")
                    verify_limits(container, memory, pids_limit)
                    state = container.attrs.get("State", {})
                if not state.get("Running") or state.get("Paused") or state.get("Restarting"):
                    raise SandboxStartUnconfirmed("sandbox start unconfirmed")
                return True

        def _init_container(self) -> Any:
            try:
                helper = self._client.containers.get(name + "_init")
            except self._docker.errors.NotFound:
                return None
            helper.reload()
            labels = helper.attrs.get("Config", {}).get("Labels", {}) or {}
            if any(labels.get(key) != value for key, value in init_options["labels"].items()):
                raise RuntimeError("refusing an unmanaged sandbox initializer")
            verify_network(helper, "none", "init")
            return helper

        def _map_path(self, path: str) -> str:
            raw = posixpath.normpath(str(path).replace("\\", "/"))
            if any(
                raw == target or raw.startswith(target + "/")
                for target in (package_mounts or {}).values()
            ):
                return raw
            return super()._map_path(path)

        def _create_container(self) -> Any:
            # Content never shares a writable mount with control-plane runtime
            # files: a crafted symlink cannot trick host-side persistence into
            # opening another user's database or a platform credential.
            try:
                volume = self._client.volumes.get(spec["volume"])
            except self._docker.errors.NotFound:
                if read_only or (
                    tracking is not None and tracking[0].requires_restored_volume(spec["agent_id"])
                ):
                    raise ExecutionConflict("workspace_volume_missing") from None
                volume = self._client.volumes.create(
                    name=spec["volume"], labels={"mosswork.agent.id": spec["agent_id"]}
                )
            if volume.attrs.get("Labels", {}).get("mosswork.agent.id") != spec[
                "agent_id"
            ] or volume.attrs.get("Options"):
                raise RuntimeError("refusing an unmanaged workspace volume")
            if tracking is not None:
                repo, node, incarnation = tracking
                repo.record_volume(spec["agent_id"], spec["volume"], node, incarnation)
            # The initializer and private container share one reservation and
            # never run together. Keep its stopped identity for crash recovery.
            if not read_only:
                helper = self._init_container()
                if helper is None:
                    helper = self._client.containers.create(**init_options)
                self._track(helper)
                helper.reload()
                verify_network(helper, "none", "init")
                verify_limits(helper, init_memory, init_options["pids_limit"])
                if helper.status == "created":
                    start_container(helper, "init")
                    helper.reload()
                    verify_network(helper, "none", "init-started")
                result = helper.wait(timeout=120)
                if result.get("StatusCode") != 0 or not stopped(helper):
                    raise RuntimeError("sandbox initialization failed")
            try:
                container = self._client.containers.create(**self._mosswork_run_options)
            except self._docker.errors.APIError as exc:
                # Workspace reads and runtime startup can acquire the same
                # persistent container concurrently.
                if exc.status_code != 409:
                    raise
                existing = self._get_named_container(name)
                if existing is None or not self._ensure_running(existing):
                    raise
                return existing
            try:
                self._ensure_running(container)
            except SandboxNetworkMismatch:
                # Only stop a proven new, running instance. Keep uncertain reservations.
                if container.attrs.get("State", {}).get("Running") is True:
                    container.stop(timeout=0)
                    if stopped(container) and tracking is not None and self._budget_token:
                        repo, node, incarnation = tracking
                        repo.release_sandbox(node, incarnation, name, self._budget_token)
                raise
            return container

        def _put_file(self, container_path: str, data: bytes) -> None:
            parent, name = posixpath.split(container_path)
            result = self._container.exec_run(["mkdir", "-p", parent])
            if result.exit_code:
                raise OSError("cannot create sandbox directory")
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w") as archive:
                info = tarfile.TarInfo(name)
                info.size, info.uid, info.gid, info.mode = len(data), 1000, 1000, 0o600
                archive.addfile(info, io.BytesIO(data))
            if not self._container.put_archive(parent, buf.getvalue()):
                raise OSError("cannot write sandbox file")

        def _get_named_container(self, name: str) -> Any:
            existing = super()._get_named_container(name)
            if existing is None:
                return None
            existing.reload()
            actual = existing.attrs
            host = actual.get("HostConfig", {})
            config = actual.get("Config", {})
            verify_network(existing, network, "lookup")
            if (
                any((config.get("Labels") or {}).get(k) != v for k, v in options["labels"].items())
                or host.get("Privileged")
                or not host.get("ReadonlyRootfs")
                or config.get("User") != "1000:1000"
                or "ALL" not in host.get("CapDrop", [])
                or "no-new-privileges:true" not in host.get("SecurityOpt", [])
                or sorted(host.get("Binds") or [])
                != sorted(
                    f"{source}:{mount['bind']}:{mount['mode']}" for source, mount in mounts.items()
                )
            ):
                raise RuntimeError(
                    "refusing an existing container with a different isolation policy"
                )
            return existing

        def _resolve_execute_env(self) -> dict[str, str]:
            from octop.infra.utils.execution_context import command_service_env

            # Workspace .env is private to this agent; never read the global env file.
            return {
                **self._workspace_dotenv(),
                **(command_service_env.get() or {}),
                "HOME": "/tmp",
                "MOSSWORK_AGENT_ID": spec["agent_id"],
            }

    mode = "ro,nocopy" if read_only else "rw,nocopy"
    mounts = {spec["volume"]: {"bind": spec["workspace_path"], "mode": mode}}
    for host, target in (package_mounts or {}).items():
        mounts[host] = {"bind": target, "mode": "ro"}
    from octop.infra.execution.profiles import (
        DEFAULT_NANO_CPUS,
        DEFAULT_PIDS_LIMIT,
        memory_bytes,
        node_sandbox_limits,
    )

    nano_cpus, pids_limit = node_sandbox_limits()
    memory = (
        int(tracking[0].sandbox_memory(tracking[1]))
        if tracking is not None
        else memory_bytes(os.environ.get("MOSSWORK_SANDBOX_MEMORY", "1g"))
    )
    if memory < 6 * 1024**2:
        raise ExecutionConflict("sandbox_budget_uninitialized")
    policy = {
        "version": 3,
        "image": spec["image"],
        "mounts": mounts,
        "agent": spec["agent_id"],
        "memory": memory,
    }
    # Keep existing default-policy names for standalone and legacy deployments.
    if (nano_cpus, pids_limit) != (DEFAULT_NANO_CPUS, DEFAULT_PIDS_LIMIT):
        policy.update(nano_cpus=nano_cpus, pids_limit=pids_limit)
    execution_labels: dict[str, str]
    if tracking is not None:
        _, node, incarnation = tracking
        execution_labels = {"org.mosswork.node": node, "org.mosswork.incarnation": incarnation}
    else:
        from octop.infra.backend.sandbox_cleanup import owner_labels

        execution_labels = owner_labels()
    if execution_labels:
        policy["execution"] = execution_labels
    if network == "bridge":
        policy["network_mode"] = network
    fingerprint = hashlib.sha256(json.dumps(policy, sort_keys=True).encode()).hexdigest()
    name = f"mosswork_private_{fingerprint[:24]}"
    container_lock = _container_locks[hash(spec["volume"]) % len(_container_locks)]
    options = {
        "image": spec["image"],
        "command": ["sleep", "infinity"],
        "entrypoint": [],
        "name": name,
        "detach": True,
        "working_dir": spec["workspace_path"],
        "user": "1000:1000",
        "read_only": True,
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"],
        "network_mode": network,
        "use_config_proxy": False,
        "pids_limit": pids_limit,
        "mem_limit": memory,
        "memswap_limit": memory,
        "nano_cpus": nano_cpus,
        "tmpfs": {"/tmp": "rw,nosuid,nodev,size=268435456,mode=1777"},
        "volumes": mounts,
        "environment": {"HOME": "/tmp"},
        # The application image's HTTP health check does not apply to a worker.
        "healthcheck": {"test": ["NONE"]},
        "labels": {
            "mosswork.isolation.policy": fingerprint,
            "mosswork.agent.id": spec["agent_id"],
            **execution_labels,
        },
    }
    init_memory = min(memory, 128 * 1024**2)
    init_options = {
        **options,
        "network_mode": "none",
        "name": name + "_init",
        "command": [
            "python3",
            "-c",
            "import os,sys; os.chown(sys.argv[1],1000,1000)",
            spec["workspace_path"],
        ],
        "user": "0:0",
        "cap_add": ["CHOWN"],
        "pids_limit": 16,
        "mem_limit": init_memory,
        "memswap_limit": init_memory,
        "volumes": {spec["volume"]: {"bind": spec["workspace_path"], "mode": "rw,nocopy"}},
        "labels": {**options["labels"], "mosswork.sandbox.init": "1"},
    }
    # __init__ acquires the container, so policy must exist before it runs.
    backend = IsolatedDockerSandbox(
        client=docker.from_env(timeout=120),
        image=spec["image"],
        workspace_dir=Path(spec["workspace_path"]),
        workspace_path=spec["workspace_path"],
        system_files_path=".mosswork",
        container_name=name,
        agent_id=spec["agent_id"],
        auto_remove=False,
        allow_network=network == "bridge",
        environment={},
    )
    return backend
