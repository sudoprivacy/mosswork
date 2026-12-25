"""Read-only capacity estimates based on durable sandbox reservations."""

from dataclasses import dataclass
from time import time
from typing import Literal

from octop.infra.db.repos.execution import ExecutionRepo


@dataclass(frozen=True)
class SharedBudget:
    limit_bytes: int
    reserved_bytes: int
    default_per_sandbox_bytes: int
    remaining_bytes: int


@dataclass(frozen=True)
class SandboxOccupant:
    agent_id: str
    name: str | None
    memory_bytes: int
    container_name: str


@dataclass(frozen=True)
class NodeCapacity:
    node_id: str
    state: str
    updated_at: int
    lease_until: int
    sandbox_slots: int | None
    reserved_slots: int
    remaining_slots: int | None
    per_sandbox_bytes: int | None
    new_sandbox_estimate: int | None
    limit_reason: str | None
    occupants: list[SandboxOccupant] | None


@dataclass(frozen=True)
class CapacitySnapshot:
    as_of: int
    tracking_state: Literal["active", "untracked", "uninitialized"]
    shared_budget: SharedBudget | None
    nodes: list[NodeCapacity]
    additional_sandbox_limit: int | None = None


def _additional_limit(nodes: list[NodeCapacity], budget: SharedBudget) -> int:
    """Upper bound ignoring placement affinity. All Workers draw from one budget."""
    remaining = budget.remaining_bytes
    count = 0
    for node in sorted(nodes, key=lambda n: n.per_sandbox_bytes or 0):
        if node.new_sandbox_estimate is not None and node.per_sandbox_bytes:
            available = min(node.new_sandbox_estimate, remaining // node.per_sandbox_bytes)
            remaining -= available * node.per_sandbox_bytes
            count += available
    return count


def capacity_snapshot(repo: ExecutionRepo, *, include_experts: bool = False) -> CapacitySnapshot:
    rows = repo.sandbox_capacity_snapshot(include_experts=include_experts)
    as_of = int(time())
    if not rows:
        return CapacitySnapshot(as_of, "uninitialized", None, [])
    row = rows[0]
    if not row["tracked"]:
        return CapacitySnapshot(as_of, "untracked", None, [])
    budget = None
    if row["limit_bytes"] and row["sandbox_bytes"]:
        reserved_bytes = int(row["reserved_bytes"])
        budget = SharedBudget(
            row["limit_bytes"],
            reserved_bytes,
            row["sandbox_bytes"],
            max(0, row["limit_bytes"] - reserved_bytes),
        )
    occupants: dict[str, list[SandboxOccupant]] = {}
    nodes: list[NodeCapacity] = []
    for row in rows:
        if row["node_id"] is None:
            continue
        if include_experts:
            node_id = row["node_id"]
            first = node_id not in occupants
            entries = occupants.setdefault(node_id, [])
            if row["memory_bytes"] is not None:
                entries.append(
                    SandboxOccupant(
                        row["agent_id"],
                        row["agent_name"],
                        row["memory_bytes"],
                        row["container_name"],
                    )
                )
            if not first:
                continue
        slots = row["sandbox_slots"] if row["placements"] else None
        free_slots = None if slots is None else max(0, slots - row["reserved_slots"])
        state = row["state"]
        if state in {"ready", "draining"} and row["lease_until"] <= as_of:
            state = "suspect"
        memory = row["sandbox_memory_bytes"] or (
            budget.default_per_sandbox_bytes if budget else None
        )
        estimate = None
        limit_reason = None
        if state == "ready" and budget is not None and memory:
            estimate = budget.remaining_bytes // memory
            if estimate == 0:
                limit_reason = "both" if free_slots == 0 else "shared_memory_full"
            elif free_slots == 0:
                limit_reason = "node_slots_full"
            if free_slots is not None:
                estimate = min(estimate, free_slots)
        nodes.append(
            NodeCapacity(
                row["node_id"],
                state,
                row["updated_at"],
                row["lease_until"],
                slots,
                row["reserved_slots"],
                free_slots,
                memory,
                estimate,
                limit_reason,
                occupants.get(row["node_id"]),
            )
        )
    return CapacitySnapshot(
        as_of,
        "active" if budget else "uninitialized",
        budget,
        nodes,
        _additional_limit(nodes, budget) if budget else None,
    )
