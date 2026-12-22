"""On-demand host telemetry for the native desktop server."""

from collections import deque
from contextlib import suppress
from pathlib import Path
from shutil import disk_usage
from threading import Lock
from time import time

import psutil

from octop.infra.execution.resource_series import STEPS, ResourceSeries, Series, Window

SAMPLE_INTERVAL = 15
METRICS = ("host_cpu", "host_memory", "host_disk")


class LocalResourceMonitor:
    def __init__(self) -> None:
        self._lock = Lock()
        self._samples: deque[tuple[int, dict[str, float]]] = deque(
            maxlen=STEPS["24h"][0] // SAMPLE_INTERVAL + 1
        )

    def read(self, data_dir: Path, window: Window) -> ResourceSeries:
        duration, step = STEPS[window]
        with self._lock:
            now = int(time())
            end = now - now % SAMPLE_INTERVAL
            samples = self._samples
            if samples and samples[-1][0] > now:
                samples.clear()
            if not samples or samples[-1][0] < end:
                values = {
                    "host_cpu": float(psutil.cpu_percent(interval=0.1)),
                    "host_memory": float(psutil.virtual_memory().available),
                }
                with suppress(OSError):
                    values["host_disk"] = float(disk_usage(data_dir).free)
                samples.append((now, values))

            buckets: dict[str, dict[int, float]] = {metric: {} for metric in METRICS}
            last_sample: dict[str, int] = {}
            for sampled_at, values in samples:
                sample_bucket = sampled_at - sampled_at % SAMPLE_INTERVAL
                if sample_bucket < end - duration:
                    continue
                bucket = end - (end - sample_bucket) // step * step
                for metric, value in values.items():
                    buckets[metric][bucket] = value
                    last_sample[metric] = sampled_at
            return ResourceSeries(
                "available",
                end,
                step,
                {
                    metric: Series(
                        list(points.items()),
                        last_sample.get(metric),
                        "fresh" if metric in samples[-1][1] else "stale" if points else "missing",
                    )
                    for metric, points in buckets.items()
                },
                source="local",
            )
