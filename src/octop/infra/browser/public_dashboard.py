"""Evidence from anonymous Grafana panel reads, independent of page text."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta, tzinfo
from typing import Any


@dataclass
class Dashboard:
    panels: dict[str, str] = field(default_factory=dict)
    samples: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    truncated: set[str] = field(default_factory=set)
    fetched: datetime | None = None
    time_selection: bool = False

    def metadata(self, body: bytes) -> None:
        def collect(panels: list[Any]) -> None:
            for panel in panels:
                if not isinstance(panel, dict):
                    continue
                if panel.get("type") == "row":
                    collect(panel.get("panels", []))
                elif panel.get("targets") and isinstance(panel.get("id"), int):
                    self.panels[str(panel["id"])] = str(panel.get("title", ""))[:160]

        parsed = json.loads(body)
        self.time_selection = parsed["dashboard"].get("timepicker", {}).get("hidden") is False
        collect(parsed["dashboard"]["panels"])

    def record(self, panel: str, body: bytes, window: dict[str, str]) -> None:
        # Tables and categorical charts contain multiple independently labelled
        # rows. Only collapse an unlabelled time series to its newest sample.
        rows: list[dict[str, Any]] = []
        self.samples[panel] = rows
        self.truncated.discard(panel)
        for result in json.loads(body)["results"].values():
            if result.get("error"):
                rows.clear()
                return
            for frame in result.get("frames", []):
                fields = frame["schema"]["fields"]
                columns = frame["data"]["values"]
                times: list[Any] = next(
                    (columns[i] for i, f in enumerate(fields) if f["type"] == "time"), []
                )
                labels = {
                    str(f.get("name", ""))[:80]: columns[i]
                    for i, f in enumerate(fields)
                    if f["type"] == "string"
                }
                for descriptor, values in zip(fields, columns, strict=True):
                    if descriptor["type"] != "number":
                        continue
                    indices = [
                        i
                        for i, value in enumerate(values)
                        if type(value) in {int, float} and math.isfinite(value)
                    ]
                    if times and not labels and indices:
                        indices = [max(indices, key=lambda i: times[i])]
                    for index in indices:
                        if len(rows) >= 256:
                            self.truncated.add(panel)
                            return
                        rows.append(
                            {
                                "field": str(descriptor.get("name", ""))[:160],
                                "value": values[index],
                                "labels": {
                                    name: str(col[index])[:160] for name, col in labels.items()
                                },
                                "timestamp_ms": times[index] if times else None,
                                "query_range": window,
                            }
                        )

    def summary(self, zone: tzinfo) -> str:
        self.fetched = datetime.now(zone)
        panels = []
        for panel, samples in self.samples.items():
            if not samples:
                continue
            rows = []
            for sample in samples:
                timestamp = sample["timestamp_ms"]
                at = None
                if type(timestamp) in {int, float} and 0 < timestamp < 2**43:
                    at = datetime.fromtimestamp(timestamp / 1000, zone).isoformat()
                rows.append(
                    {
                        "field": sample["field"],
                        "value": sample["value"],
                        "labels": sample["labels"],
                        "data_at": at,
                    }
                )
            panels.append(
                {
                    "panel": self.panels.get(panel, panel),
                    "query_range": samples[0]["query_range"],
                    "samples": rows,
                }
            )
        return json.dumps(panels, ensure_ascii=False, separators=(",", ":")) if panels else ""

    @property
    def complete(self) -> bool:
        return (
            not self.truncated
            and bool(self.panels)
            and all(self.samples.get(key) for key in self.panels.keys() | self.samples.keys())
        )

    def daily_window(self) -> tuple[int, datetime] | None:
        """Return a verified day offset and local cutoff for day-to-date queries."""
        if not self.complete or self.fetched is None or not self.time_selection:
            return None
        start = self.fetched.replace(hour=0, minute=0, second=0, microsecond=0)
        cutoff = self.fetched
        day: int | None = None
        for rows in self.samples.values():
            for row in rows:
                window = row["query_range"]
                try:
                    earliest, end = (
                        datetime.fromtimestamp(int(window[k]) / 1000, start.tzinfo)
                        for k in ("from", "to")
                    )
                    at = datetime.fromtimestamp(row["timestamp_ms"] / 1000, start.tzinfo)
                except (TypeError, OSError, ValueError, OverflowError):
                    return None
                offset = (start.date() - at.date()).days
                if offset not in {0, 1} or day not in {None, offset}:
                    return None
                if earliest != start - timedelta(days=offset) or not earliest <= at <= end:
                    return None
                if end > self.fetched - timedelta(days=offset) + timedelta(minutes=1):
                    return None
                day = offset
                cutoff = min(cutoff, at)
        return (day, cutoff) if day is not None else None
