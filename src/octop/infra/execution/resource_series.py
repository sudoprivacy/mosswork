"""Fixed Prometheus queries for the enterprise resource monitoring page."""

import asyncio
import json
import math
from dataclasses import dataclass
from time import time
from typing import Literal

import httpx

Window = Literal["1h", "6h", "24h"]
STEPS: dict[Window, tuple[int, int]] = {"1h": (3600, 15), "6h": (21600, 60), "24h": (86400, 240)}
FRESH_SECONDS = 30


@dataclass(frozen=True)
class Series:
    points: list[tuple[int, float]]
    sampled_at: int | None
    state: Literal["fresh", "stale", "missing", "unavailable"]


@dataclass(frozen=True)
class ResourceSeries:
    state: Literal["available", "unconfigured", "unavailable"]
    end: int
    step: int
    series: dict[str, Series]
    source: Literal["prometheus", "local"] = "prometheus"


def queries(node: str, mountpoint: str) -> dict[str, str]:
    runtime = f'job="mosswork-runtime",node_id={json.dumps(node)}'
    docker_node = json.dumps("" if node == "local" else node)
    cgroup = f'job="cadvisor",container_label_org_mosswork_node={docker_node}'
    host = 'job="node-exporter"'
    host_up = f"max(up{{{host}}} == 1)"
    docker_up = 'max(up{job="cadvisor"} == 1)'
    runtime_up = f"max(mosswork_runtime_info{{{runtime}}})"
    runtime_count = f"max(mosswork_running_sandboxes{{{runtime}}})"
    empty = f"({runtime_count} == 0)"
    sandbox_memory = f"sum(container_memory_working_set_bytes{{{cgroup}}})"
    sandbox_cpu = f"sum(rate(container_cpu_usage_seconds_total{{{cgroup}}}[1m]))"
    return {
        "host_cpu": f'(100 * (1 - avg(rate(node_cpu_seconds_total{{{host},mode="idle"}}[1m])))) and {host_up}',
        "host_memory": f"max(node_memory_MemAvailable_bytes{{{host}}}) and {host_up}",
        "host_disk": (
            f"max(node_filesystem_avail_bytes{{{host},mountpoint={json.dumps(mountpoint)}}})"
            f" and {host_up}"
        ),
        "sandbox_memory": f"({sandbox_memory} or {empty}) and {docker_up}",
        "sandbox_cpu": f"({sandbox_cpu} or {empty}) and {docker_up}",
        "running_sandboxes": runtime_count,
        "loaded_experts": f"max(mosswork_loaded_experts{{{runtime}}})",
        "running_tasks": f"max(mosswork_running_tasks{{{runtime}}})",
        "acquires": f"sum(increase(mosswork_sandbox_acquire_total{{{runtime}}}[5m])) and {runtime_up}",
        "duration": (
            "histogram_quantile(0.95, sum by (le) "
            f"(rate(mosswork_sandbox_acquire_duration_seconds_bucket{{{runtime}}}[5m]))) and {runtime_up}"
        ),
        **{
            reason: (
                f'sum(increase(mosswork_sandbox_acquire_total{{{runtime},result="rejected",'
                f'reason="{reason}"}}[5m])) and {runtime_up}'
            )
            for reason in ("shared_memory_full", "node_slots_full", "both")
        },
    }


def _source_queries(node: str) -> dict[str, str]:
    return {
        "host": 'max(timestamp(up{job="node-exporter"} == 1))',
        "sandbox": 'max(timestamp(up{job="cadvisor"} == 1))',
        "runtime": f'max(timestamp(mosswork_runtime_info{{job="mosswork-runtime",node_id={json.dumps(node)}}}))',
    }


def _points(values: list[list[float | str]]) -> list[tuple[int, float]]:
    points = [(int(float(timestamp)), float(value)) for timestamp, value in values]
    return [(timestamp, value) for timestamp, value in points if math.isfinite(value)]


async def resource_series(
    origin: str, node: str, window: Window, mountpoint: str
) -> ResourceSeries:
    duration, step = STEPS[window]
    end = int(time())
    if not origin:
        return ResourceSeries("unconfigured", end, step, {})
    try:
        url = httpx.URL(origin)
    except httpx.InvalidURL:
        return ResourceSeries("unavailable", end, step, {})
    if url.scheme not in {"http", "https"} or not url.host or url.userinfo:
        return ResourceSeries("unavailable", end, step, {})

    async with httpx.AsyncClient(timeout=2, trust_env=False) as client:

        async def read(query: str) -> list[tuple[int, float]] | None:
            try:
                result = await client.get(
                    url.copy_with(path="/api/v1/query_range", query=None, fragment=None),
                    params={
                        "query": query,
                        "start": end - duration,
                        "end": end,
                        "step": step,
                        "lookback_delta": "30s",
                        "timeout": "1500ms",
                    },
                )
                result.raise_for_status()
                body = result.json()
                rows = body["data"]["result"]
                if body["status"] != "success" or len(rows) > 1:
                    raise ValueError("expected one aggregated resource series")
                return _points(rows[0]["values"]) if rows else []
            except (httpx.HTTPError, ValueError, OverflowError, KeyError, IndexError, TypeError):
                return None

        try:
            async with asyncio.timeout(3):
                metrics = queries(node, mountpoint)
                sources = _source_queries(node)
                requested = {**metrics, **sources}
                results = dict(
                    zip(
                        requested,
                        await asyncio.gather(*(read(query) for query in requested.values())),
                        strict=True,
                    )
                )
        except TimeoutError:
            return ResourceSeries("unavailable", end, step, {})
    source_samples = {key: dict(results[key] or []) for key in sources}
    data: dict[str, Series] = {}
    for key in metrics:
        points = results[key]
        prefix = key.split("_", 1)[0]
        source = prefix if prefix in sources else "runtime"
        if points is None or results[source] is None:
            data[key] = Series([], None, "unavailable")
        elif not points:
            data[key] = Series([], None, "missing")
        else:
            sampled_at = source_samples[source].get(points[-1][0])
            data[key] = Series(
                points,
                int(sampled_at) if sampled_at is not None else None,
                "fresh" if sampled_at is not None and end - sampled_at < FRESH_SECONDS else "stale",
            )
    return ResourceSeries(
        "unavailable"
        if all(entry.state == "unavailable" for entry in data.values())
        else "available",
        end,
        step,
        data,
    )
