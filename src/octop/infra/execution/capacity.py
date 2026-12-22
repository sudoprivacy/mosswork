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


@dataclass(frozen=True)
class CapacitySnapshot:
    as_of: int
    tracking_state: Literal["active", "untracked", "uninitialized"]
    shared_budget: SharedBudget | None
    nodes: list[NodeCapacity]


def capacity_snapshot(repo: ExecutionRepo) -> CapacitySnapshot:
    rows = repo.sandbox_capacity_snapshot()
    as_of = int(time())
    if not rows:
        return CapacitySnapshot(as_of, "uninitialized", None, [])
    row = rows[0]
    if not row["tracked"]:
        return CapacitySnapshot(as_of, "untracked", None, [])
    budget = None
    if row["limit_bytes"] and row["sandbox_bytes"]:
        budget = SharedBudget(
            row["limit_bytes"],
            row["reserved_bytes"],
            row["sandbox_bytes"],
            max(0, row["limit_bytes"] - row["reserved_bytes"]),
        )
    nodes = []
    for row in rows:
        if row["node_id"] is None:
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
            )
        )
    return CapacitySnapshot(as_of, "active" if budget else "uninitialized", budget, nodes)
