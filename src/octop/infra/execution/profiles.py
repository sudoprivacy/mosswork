"""Conservative admission presets; these are budgets, not measured capacities."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass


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
        result[node] = WorkerResource(
            sandbox_slots=sandbox_slots,
            tasks_per_sandbox=tasks_per_sandbox,
            sandbox_memory=sandbox_memory,
        )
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
