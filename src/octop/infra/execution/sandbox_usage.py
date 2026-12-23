"""Best-effort Docker working set samples. Scheduling uses durable reservations."""

from __future__ import annotations

import time
from contextlib import closing
from typing import Any


def working_set(stats: dict[str, Any]) -> int:
    """Follow docker stats on cgroup v1 and v2, excluding inactive file cache."""
    memory = stats["memory_stats"]
    usage = int(memory["usage"])
    counters = memory.get("stats", {})
    cache = int(counters.get("total_inactive_file", counters.get("inactive_file", 0)))
    return usage - cache if 0 <= cache < usage else usage


def sample_sandboxes(node: str, incarnation: str) -> dict[str, int]:
    from docker.client import DockerClient

    labels = [
        f"org.mosswork.node={node}",
        f"org.mosswork.incarnation={incarnation}",
        "mosswork.agent.id",
    ]
    total = 0
    with closing(DockerClient.from_env(timeout=3)) as client:
        for container in client.containers.list(filters={"label": labels}, sparse=True):
            # Include the short-lived initializer while it consumes memory.
            total += working_set(container.stats(stream=False, one_shot=True))
    return {"sandbox_usage_bytes": total, "sandbox_sampled_at": int(time.time())}


def attach_samples(
    nodes: list[dict[str, Any]], samples: dict[str, tuple[str, dict[str, int]]]
) -> None:
    for node in nodes:
        sample = samples.get(node["node_id"])
        if sample and sample[0] == node["incarnation"]:
            node.update(sample[1])
