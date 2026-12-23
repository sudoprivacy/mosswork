"""Run the packaged evaluation using the same runner as the CLI."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from contextlib import AbstractAsyncContextManager
from contextvars import Context
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import uuid4

from octop import __version__
from octop.infra.agent_eval.report import read_results, write_report
from octop.infra.agent_eval.runner import read_fixtures, run
from octop.infra.agent_eval.spec import Dataset, ExpertVersion, relative_path
from octop.infra.agent_eval.transport import TestServer

logger = logging.getLogger(__name__)
SAMPLE = Path(__file__).with_name("samples") / "sales_summary"
Outcome = Literal["running", "completed", "failed", "interrupted"]


@dataclass(frozen=True)
class EvaluationSummary:
    run_id: str
    state: Outcome
    created_at: int
    model: str
    planned: int


class EvaluationBusy(Exception):
    """An online evaluation is already active in this server process."""


class OnlineEvaluations:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.task: asyncio.Task[None] | None = None
        self.active: tuple[int, str] | None = None

    def _directory(self, owner: int, run_id: str) -> Path:
        return self.root / str(owner) / run_id

    def latest(self, owner: int) -> str | None:
        marker = self.root / str(owner) / "latest"
        return marker.read_text(encoding="ascii") if marker.is_file() else None

    def start(
        self,
        owner: int,
        *,
        model: str,
        suite: Literal["quick", "full"],
        repeat: int,
        session: AbstractAsyncContextManager[TestServer],
    ) -> str:
        if self.task is not None and not self.task.done():
            raise EvaluationBusy
        dataset = Dataset.model_validate_json((SAMPLE / "dataset.json").read_bytes())
        if suite == "quick":
            dataset = dataset.model_copy(update={"cases": dataset.cases[:1]})
        fixtures = read_fixtures(dataset, SAMPLE)
        versions = {}
        for side in ("baseline", "candidate"):
            raw = json.loads((SAMPLE / f"{side}.json").read_bytes())
            versions[side] = ExpertVersion.model_validate(
                {**raw, "model": model, "code_revision": __version__}
            )

        run_id = uuid4().hex
        output = self._directory(owner, run_id)
        output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        staged = output.parent / f"{run_id}.latest"
        staged.write_text(run_id, encoding="ascii")
        staged.replace(output.parent / "latest")
        self.active = (owner, run_id)
        self.task = asyncio.create_task(
            self._execute(session, dataset, fixtures, versions, output, run_id, repeat),
            name=f"agent-eval-{run_id}",
            context=Context(),
        )
        return run_id

    async def _execute(
        self,
        session: AbstractAsyncContextManager[TestServer],
        dataset: Dataset,
        fixtures: dict[str, dict[str, bytes]],
        versions: dict[str, ExpertVersion],
        output: Path,
        run_id: str,
        repeat: int,
    ) -> None:
        outcome: Outcome = "interrupted"
        try:
            async with session as site:
                await run(
                    dict.fromkeys(versions, site),
                    dataset,
                    fixtures,
                    versions,
                    output,
                    repeat=repeat,
                    concurrency=1,
                    timeout=180,
                    run_id=run_id,
                )
            await asyncio.to_thread(write_report, output)
            outcome = "completed"
        except asyncio.CancelledError:
            raise
        except Exception:
            outcome = "failed"
            logger.exception("Online Agent evaluation failed run=%s", run_id)
        finally:
            try:
                output.mkdir(mode=0o700, exist_ok=True)
                (output / "outcome").write_text(outcome, encoding="ascii")
            finally:
                self.active = None

    def _outcome(self, owner: int, run_id: str, output: Path) -> Outcome | None:
        if self.active == (owner, run_id):
            return "running"
        if not output.is_dir():
            return "interrupted" if self.latest(owner) == run_id else None
        marker = output / "outcome"
        state = marker.read_text(encoding="ascii") if marker.is_file() else ""
        if state == "completed":
            return "completed"
        if state == "failed":
            return "failed"
        return "interrupted"

    def history(self, owner: int, limit: int) -> list[EvaluationSummary]:
        directory = self.root / str(owner)
        if not directory.is_dir():
            return []
        runs = []
        for folder in directory.iterdir():
            if re.fullmatch(r"[a-f0-9]{32}", folder.name) is None:
                continue
            manifest = folder / "run.json"
            if manifest.is_file():
                runs.append((manifest.stat().st_mtime_ns, manifest))

        summaries = []
        for modified, manifest in sorted(runs, reverse=True):
            run_id = manifest.parent.name
            try:
                config = json.loads(manifest.read_bytes())
            except (UnicodeError, json.JSONDecodeError):
                continue  # An interrupted write can leave an incomplete manifest.
            outcome = self._outcome(owner, run_id, manifest.parent)
            if outcome is None:
                continue
            summaries.append(
                EvaluationSummary(
                    run_id=run_id,
                    state=outcome,
                    created_at=modified // 1_000_000_000,
                    model=config["versions"]["baseline"]["model"],
                    planned=len(config["planned"]),
                )
            )
            if len(summaries) == limit:
                break
        return summaries

    def snapshot(self, owner: int, run_id: str) -> tuple[Outcome, str | None, str | None] | None:
        output = self._directory(owner, run_id)
        outcome = self._outcome(owner, run_id, output)
        if outcome is None:
            return None
        manifest = output / "run.json"
        journal = output / "results.jsonl"
        if not (manifest.is_file() and journal.is_file()):
            return outcome, None, None
        data = journal.read_bytes()
        return (
            outcome,
            manifest.read_text(encoding="utf-8"),
            data[: data.rfind(b"\n") + 1].decode("utf-8"),
        )

    def file(self, owner: int, run_id: str, name: str) -> Path | None:
        output = self._directory(owner, run_id)
        if name != "report.md":
            try:
                relative_path(name)
            except ValueError:
                return None
            if not name.startswith("artifacts/") or not (output / "results.jsonl").is_file():
                return None
            if not any(name in row.get("artifacts", ()) for row in read_results(output).values()):
                return None
        path = output / name
        return path if path.is_file() else None

    async def close(self) -> None:
        if self.task is not None and not self.task.done():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
