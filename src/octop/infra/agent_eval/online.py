"""Run the packaged evaluation using the same runner as the CLI."""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import AbstractAsyncContextManager
from contextvars import Context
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
            self._execute(session, dataset, fixtures, versions, output, run_id),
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
                    repeat=1,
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

    def snapshot(self, owner: int, run_id: str) -> tuple[Outcome, str | None, str | None] | None:
        output = self._directory(owner, run_id)
        if self.active == (owner, run_id):
            outcome: Outcome = "running"
        elif not output.is_dir():
            if self.latest(owner) != run_id:
                return None
            outcome = "interrupted"
        else:
            marker = output / "outcome"
            state = marker.read_text(encoding="ascii") if marker.is_file() else ""
            outcome = (
                "completed"
                if state == "completed"
                else "failed"
                if state == "failed"
                else "interrupted"
            )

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
