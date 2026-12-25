"""Read the pinned WorkBench task CSVs without importing the benchmark runtime."""

from __future__ import annotations

import ast
import csv
import hashlib
import os
import subprocess
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Any

from pydantic import BaseModel


class WorkBenchUnavailable(RuntimeError):
    """The configured WorkBench checkout is missing or incomplete."""


@dataclass(frozen=True)
class WorkBenchTask:
    task_id: str
    domain: str
    source_row: int
    task: str
    base_template: str
    chosen_template: str
    domains: tuple[str, ...]
    outcome: tuple[str, ...]
    task_hash: str

    def public(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "domain": self.domain,
            "source_row": self.source_row,
            "task": self.task,
            "base_template": self.base_template,
            "chosen_template": self.chosen_template,
            "domains": list(self.domains),
            "task_hash": self.task_hash,
        }


class DailyVisits(BaseModel):
    date: str
    total_visits: int = 0
    user_engaged: int = 0
    session_duration_seconds: float = 0
    visits_direct: int = 0
    visits_referral: int = 0
    visits_search_engine: int = 0
    visits_social_media: int = 0


class WorkBenchCatalog:
    """Catalog and verifier entry point for one WorkBench checkout."""

    def __init__(self, root: Path) -> None:
        self.root = root.expanduser().resolve()
        self.tasks_root = self.root / "data" / "processed" / "tasks_and_outcomes"
        if not self.tasks_root.is_dir():
            raise WorkBenchUnavailable(f"WorkBench task directory not found: {self.tasks_root}")
        self.python = (
            self.root / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        )
        if not self.python.is_file() or not (self.root / "src/evals/metrics.py").is_file():
            raise WorkBenchUnavailable("Run uv sync --frozen in WorkBench")
        self._tasks = self._load_tasks()
        self.files_sha256 = {
            str(path.relative_to(self.root)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in [
                *(path for _, path in self._domain_paths()),
                *(self.root / "data/processed").glob("*.csv"),
                self.root / "data/raw/email_addresses.csv",
                *(self.root / "src").rglob("*.py"),
                self.root / "uv.lock",
            ]
        }
        self.revision = self._revision()

    @cached_property
    def daily_visits(self) -> list[DailyVisits]:
        name = "data/processed/analytics_data.csv"
        data = (self.root / name).read_bytes()
        if hashlib.sha256(data).hexdigest() != self.files_sha256[name]:
            raise WorkBenchUnavailable("WorkBench files changed")
        days: dict[str, DailyVisits] = {}
        for row in csv.DictReader(data.decode("utf-8").splitlines()):
            date = row["date_of_visit"]
            day = days.setdefault(date, DailyVisits(date=date))
            day.total_visits += 1
            day.user_engaged += int(row["user_engaged"] == "True")
            day.session_duration_seconds += float(row["session_duration_seconds"])
            source = "visits_" + row["traffic_source"].replace(" ", "_")
            if source in DailyVisits.model_fields:
                setattr(day, source, getattr(day, source) + 1)
        for day in days.values():
            day.session_duration_seconds /= day.total_visits
        return [days[key] for key in sorted(days)]

    def check_files(self) -> None:
        """Reject changed inputs before opening a worker with stale answers."""
        try:
            for name, expected in self.files_sha256.items():
                if hashlib.sha256((self.root / name).read_bytes()).hexdigest() != expected:
                    raise WorkBenchUnavailable("WorkBench files changed")
        except OSError as exc:
            raise WorkBenchUnavailable("WorkBench files unavailable") from exc

    def _domain_paths(self) -> list[tuple[str, Path]]:
        paths: list[tuple[str, Path]] = []
        for path in sorted(self.tasks_root.glob("*_tasks_and_outcomes.csv")):
            domain = path.name.removesuffix("_tasks_and_outcomes.csv")
            paths.append((domain, path))
        if not paths:
            raise WorkBenchUnavailable(f"No WorkBench task CSVs found in {self.tasks_root}")
        return paths

    def _load_tasks(self) -> tuple[WorkBenchTask, ...]:
        tasks: list[WorkBenchTask] = []
        for domain, path in self._domain_paths():
            with path.open(encoding="utf-8", newline="") as stream:
                for source_row, row in enumerate(csv.DictReader(stream)):
                    task = row["task"]
                    if not task.strip():
                        raise WorkBenchUnavailable("Empty task")
                    domains = self._list_value(row.get("domains"), default=(domain,))
                    outcome = self._list_value(row.get("outcome"))
                    task_id = f"{domain}-{source_row:03d}"
                    task_hash = hashlib.sha256(task.encode("utf-8")).hexdigest()
                    tasks.append(
                        WorkBenchTask(
                            task_id=task_id,
                            domain=domain,
                            source_row=source_row,
                            task=task,
                            base_template=str(row.get("base_template") or ""),
                            chosen_template=str(row.get("chosen_template") or ""),
                            domains=domains,
                            outcome=outcome,
                            task_hash=task_hash,
                        )
                    )
        return tuple(tasks)

    @staticmethod
    def _list_value(raw: str | None, default: tuple[str, ...] = ()) -> tuple[str, ...]:
        if not raw and default:
            return default
        try:
            value = ast.literal_eval(raw or "")
        except (SyntaxError, ValueError) as exc:
            raise WorkBenchUnavailable("Invalid task data") from exc
        if isinstance(value, list) and all(isinstance(item, str) for item in value):
            return tuple(str(item) for item in value)
        raise WorkBenchUnavailable("Invalid task data")

    def _revision(self) -> str:
        try:
            result = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=self.root,
                check=True,
                capture_output=True,
                text=True,
                timeout=5,
            )
            if (self.root / ".git").exists():
                return result.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
        digest = hashlib.sha256()
        for path, value in sorted(self.files_sha256.items()):
            digest.update(f"{path}:{value}".encode())
        return f"sha256:{digest.hexdigest()}"

    @property
    def domains(self) -> tuple[str, ...]:
        return tuple(sorted({task.domain for task in self._tasks}))

    def category_counts(self) -> list[dict[str, Any]]:
        counts = dict.fromkeys(self.domains, 0)
        for task in self._tasks:
            counts[task.domain] += 1
        return [{"category": name, "count": counts[name]} for name in sorted(counts)]

    def list_tasks(
        self,
        *,
        categories: set[str] | None = None,
        query: str = "",
        page: int = 1,
        page_size: int = 50,
    ) -> tuple[list[dict[str, Any]], int]:
        normalized_query = query.strip().casefold()
        filtered = [
            task
            for task in self._tasks
            if (not categories or task.domain in categories)
            and (
                not normalized_query
                or normalized_query in task.task.casefold()
                or normalized_query in task.task_id.casefold()
                or normalized_query in task.base_template.casefold()
                or normalized_query in task.chosen_template.casefold()
            )
        ]
        start = (page - 1) * page_size
        return [task.public() for task in filtered[start : start + page_size]], len(filtered)

    def get_task(self, task_id: str) -> WorkBenchTask | None:
        return next((task for task in self._tasks if task.task_id == task_id), None)
