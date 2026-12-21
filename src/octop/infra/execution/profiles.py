"""Conservative admission presets; these are budgets, not measured capacities."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from decimal import Decimal

DEFAULT_NANO_CPUS = 1_000_000_000
DEFAULT_PIDS_LIMIT = 128


def sandbox_limits(cpus: object = 1, pids: object = DEFAULT_PIDS_LIMIT) -> tuple[int, int]:
    """Convert a signed JSON CPU quota to Docker's integer NanoCPUs."""
    if type(cpus) not in (int, float):
        raise ValueError("sandbox_cpus must be a positive number")
    quota = Decimal(str(cpus)) * DEFAULT_NANO_CPUS
    if (
        not quota.is_finite()
        or not 10_000_000 <= quota < 2**63
        or quota != quota.to_integral_value()
    ):
        raise ValueError("sandbox_cpus must be at least 0.01 and representable in NanoCPUs")
    if not isinstance(pids, int) or isinstance(pids, bool) or not 1 <= pids < 2**63:
        raise ValueError("sandbox_pids_limit must be a positive integer")
    return int(quota), pids


def node_sandbox_limits() -> tuple[int, int]:
    """Use the same effective limits at registration and sandbox acquisition."""
    nano_cpus = int(os.environ.get("MOSSWORK_NODE_SANDBOX_NANO_CPUS", str(DEFAULT_NANO_CPUS)))
    pids = int(os.environ.get("MOSSWORK_NODE_SANDBOX_PIDS_LIMIT", str(DEFAULT_PIDS_LIMIT)))
    if not 10_000_000 <= nano_cpus < 2**63 or not 1 <= pids < 2**63:
        raise ValueError("invalid node sandbox limits")
    return nano_cpus, pids


@dataclass(frozen=True)
class ExecutionProfile:
    running: int
    queued: int
    threads: int
    sandbox_memory: int
    sandbox_total_memory: int


@dataclass(frozen=True)
class WorkerResource:
    sandbox_slots: int
    tasks_per_sandbox: int
    sandbox_memory: int
    sandbox_nano_cpus: int = DEFAULT_NANO_CPUS
    sandbox_pids_limit: int = DEFAULT_PIDS_LIMIT

    @property
    def running_slots(self) -> int:
        return self.sandbox_slots * self.tasks_per_sandbox

    @property
    def sandbox_total_memory(self) -> int:
        return self.sandbox_slots * self.sandbox_memory


def profile() -> ExecutionProfile:
    name = os.environ.get("MOSSWORK_RESOURCE_PROFILE", "4g")
    values = {
        "4g": ExecutionProfile(2, 128, 8, 256 * 1024**2, 512 * 1024**2),
        "8g": ExecutionProfile(4, 256, 12, 384 * 1024**2, 1536 * 1024**2),
        "16g": ExecutionProfile(8, 512, 16, 512 * 1024**2, 4096 * 1024**2),
    }
    if name not in values:
        raise ValueError("MOSSWORK_RESOURCE_PROFILE must be 4g, 8g or 16g")
    return values[name]


def memory_bytes(value: str) -> int:
    """Explicit binary Docker-style sizes; reject zero, fractions and unknown units."""
    match = re.fullmatch(r"([1-9][0-9]*)\s*([bkmg]?)", value.strip().lower())
    if not match:
        raise ValueError("memory must be positive bytes or an integer with k/m/g suffix")
    return int(match[1]) * {"": 1, "b": 1, "k": 1024, "m": 1024**2, "g": 1024**3}[match[2]]


def worker_resources(raw: str) -> dict[str, WorkerResource]:
    """Parse signed per-worker execution resources from the control environment."""
    try:
        value = json.loads(raw)
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError("MOSSWORK_WORKER_RESOURCES must be a JSON object") from exc
    if not isinstance(value, dict) or not value:
        raise ValueError("MOSSWORK_WORKER_RESOURCES must contain at least one worker")
    result: dict[str, WorkerResource] = {}
    for node, item in value.items():
        if not isinstance(node, str) or not isinstance(item, dict):
            raise ValueError("invalid worker resource definition")
        try:
            sandbox_slots = item["sandbox_slots"]
            tasks_per_sandbox = item["tasks_per_sandbox"]
            sandbox_memory = memory_bytes(str(item["sandbox_memory"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"invalid resources for worker {node!r}") from exc
        if (
            type(sandbox_slots) is not int
            or type(tasks_per_sandbox) is not int
            or not 1 <= sandbox_slots <= 4096
            or not 1 <= tasks_per_sandbox <= 4096
        ):
            raise ValueError(f"invalid capacity for worker {node!r}")
        if not 6 * 1024**2 <= sandbox_memory <= 1024**5:
            raise ValueError(f"invalid sandbox memory for worker {node!r}")
        if sandbox_slots * tasks_per_sandbox > 65536:
            raise ValueError(f"worker {node!r} capacity is too large")
        nano_cpus, pids = sandbox_limits(
            item.get("sandbox_cpus", 1), item.get("sandbox_pids_limit", DEFAULT_PIDS_LIMIT)
        )
        result[node] = WorkerResource(
            sandbox_slots=sandbox_slots,
            tasks_per_sandbox=tasks_per_sandbox,
            sandbox_memory=sandbox_memory,
            sandbox_nano_cpus=nano_cpus,
            sandbox_pids_limit=pids,
        )
    if sum(item.running_slots for item in result.values()) > 65536:
        raise ValueError("aggregate worker capacity is too large")
    if sum(item.sandbox_total_memory for item in result.values()) > 1024**5:
        raise ValueError("worker sandbox memory budget is too large")
    return result


def resource_profile(resources: dict[str, WorkerResource]) -> ExecutionProfile:
    """Build aggregate limits from per-worker resources."""
    running = sum(item.running_slots for item in resources.values())
    sandbox_total = sum(item.sandbox_total_memory for item in resources.values())
    return ExecutionProfile(
        running=running,
        queued=max(128, running * 64),
        threads=max(4, max(item.running_slots for item in resources.values())),
        sandbox_memory=max(item.sandbox_memory for item in resources.values()),
        sandbox_total_memory=sandbox_total,
    )


def worker_threads() -> int:
    """Return a worker-local thread budget, with legacy profile fallback."""
    configured = os.environ.get("MOSSWORK_NODE_THREADS", "").strip()
    if configured:
        if not configured.isdigit() or not 1 <= int(configured) <= 65536:
            raise ValueError("MOSSWORK_NODE_THREADS must be a positive integer")
        return int(configured)
    capacity = os.environ.get("MOSSWORK_NODE_CAPACITY", "").strip()
    if capacity.isdigit() and int(capacity) > 0:
        return max(4, int(capacity))
    return profile().threads


def model_concurrency() -> int:
    """An operator opt-in limit, independent of host/tool resource presets."""
    value = os.environ.get("MOSSWORK_MODEL_CONCURRENCY", "0").strip()
    if not re.fullmatch(r"[0-9]+", value):
        raise ValueError("MOSSWORK_MODEL_CONCURRENCY must be 0 (unlimited) or a positive integer")
    return int(value)
