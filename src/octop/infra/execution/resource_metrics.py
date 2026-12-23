"""Prometheus metrics recorded by the process that owns sandbox operations."""

from contextlib import closing

from docker.api.client import APIClient
from docker.errors import DockerException
from docker.utils.utils import kwargs_from_env
from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, generate_latest
from prometheus_client.metrics_core import Metric
from requests.exceptions import RequestException

REGISTRY = CollectorRegistry()
SANDBOX_ACQUIRE = Counter(
    "mosswork_sandbox_acquire_total",
    "Docker sandbox acquisition attempts",
    ["operation", "result", "reason"],
    registry=REGISTRY,
)
SANDBOX_ACQUIRE_DURATION = Histogram(
    "mosswork_sandbox_acquire_duration_seconds",
    "Docker sandbox acquisition latency",
    ["operation"],
    registry=REGISTRY,
)


for operation in ("create", "wake", "reuse", "unknown"):
    for reason in ("shared_memory_full", "node_slots_full", "both"):
        SANDBOX_ACQUIRE.labels(operation, "rejected", reason)
    SANDBOX_ACQUIRE.labels(operation, "success", "none")
    SANDBOX_ACQUIRE.labels(operation, "unknown", "docker_unconfirmed")
    SANDBOX_ACQUIRE.labels(operation, "error", "runtime_error")
    SANDBOX_ACQUIRE_DURATION.labels(operation)


def running_sandboxes(node: str | None) -> int | None:
    try:
        with closing(APIClient(timeout=2, **kwargs_from_env())) as client:
            containers = client.containers(
                filters={"status": "running", "label": "mosswork.isolation.policy"}
            )
            return sum(
                1
                for container in containers
                if container["Labels"].get("org.mosswork.node") == node
                and "mosswork.sandbox.init" not in container["Labels"]
            )
    except (DockerException, RequestException):
        return None


def sandbox_metrics(
    node: str, *, loaded: int | None, running: int | None, containers: int | None
) -> bytes:
    snapshot = CollectorRegistry()
    for name, help_text, value in (
        ("mosswork_loaded_experts", "Loaded expert instances", loaded),
        ("mosswork_running_tasks", "Running server-side execution tasks", running),
        ("mosswork_running_sandboxes", "Running Docker work containers", containers),
        ("mosswork_runtime_info", "Running Mosswork monitoring target", 1),
    ):
        if value is not None:
            Gauge(name, help_text, registry=snapshot).set(value)

    class NodeMetrics:
        def collect(self) -> list[Metric]:
            metrics = [*REGISTRY.collect(), *snapshot.collect()]
            for metric in metrics:
                metric.samples = [
                    sample._replace(labels={**sample.labels, "node_id": node})
                    for sample in metric.samples
                ]
            return metrics

    return generate_latest(NodeMetrics())
