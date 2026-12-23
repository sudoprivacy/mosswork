"""Run each attempt in a fresh expert and persist its outcome as it completes."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from dataclasses import asdict
from pathlib import Path
from time import monotonic
from typing import Any
from uuid import uuid4

import httpx
from websockets.exceptions import WebSocketException

from octop.infra.agent_eval.spec import Case, Dataset, ExpertVersion, evaluate, version_metadata
from octop.infra.agent_eval.transport import MAX_ARTIFACT_BYTES, EvaluationError, TestServer


def read_fixtures(dataset: Dataset, folder: Path) -> dict[str, dict[str, bytes]]:
    root = folder.resolve()
    cases = {}
    for case in dataset.cases:
        files = {}
        for destination, source in case.fixtures.items():
            path = (root / source).resolve()
            if not path.is_relative_to(root) or path.stat().st_size > MAX_ARTIFACT_BYTES:
                raise ValueError(f"invalid fixture for {case.case_id}: {source}")
            files[destination] = path.read_bytes()
        cases[case.case_id] = files
    return cases


def append_event(output: Path, event: dict[str, Any]) -> None:
    with (output / "results.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(event, ensure_ascii=False) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


async def _attempt(
    server: TestServer,
    case: Case,
    version: ExpertVersion,
    fixtures: dict[str, bytes],
    output: Path,
    key: dict[str, Any],
    timeout: float,
) -> None:
    started = monotonic()
    attempt = key["attempt_id"]
    append_event(output, {**key, "event": "started"})
    result = {
        **key,
        "event": "finished",
        "status": "infra_error",
        "thread_id": None,
        "execution_id": None,
        "tokens": None,
        "assertions": [],
        "artifacts": [],
        "trace": None,
        "trace_sync": "pending",
        "review": case.review,
    }
    agent = None
    turn_active = False
    try:
        async with asyncio.timeout(timeout):
            agent = await server.create_agent(f"eval-{attempt}", version)
            result["agent_id"] = agent
            append_event(output, {**key, "event": "agent_created", "agent_id": agent})
            thread = await server.thread(agent)
            result["thread_id"] = thread
            append_event(output, {**key, "event": "thread_created", "thread_id": thread})
            workspace = await server.workspace(agent, thread)
            for path, fixture in fixtures.items():
                await server.fixture(agent, f"{workspace}/{path}", fixture)
            turn_active = True
            turn = await server.chat(
                agent,
                thread,
                case.prompt,
                {
                    "run_id": key["run_id"],
                    "attempt_id": attempt,
                    "case_id": case.case_id,
                    "version_digest": str(version_metadata(version)["config_sha256"]),
                },
                model=version.model,
            )
            turn_active = False
            result["execution_id"] = turn.execution_id
            result["tokens"] = turn.tokens
            artifacts = {}
            for path in sorted({check.path for check in case.assertions if check.path is not None}):
                blob = await server.artifact(agent, f"{workspace}/{path}")
                if blob is not None:
                    artifacts[path] = blob
                    local = Path("artifacts") / attempt / path
                    (output / local).parent.mkdir(parents=True, exist_ok=True)
                    (output / local).write_bytes(blob)
                    result["artifacts"].append(local.as_posix())
            checks = [evaluate(check, artifacts, turn.text) for check in case.assertions]
            result["assertions"] = [asdict(check) for check in checks]
            result["status"] = (
                "fail"
                if any(not check.passed for check in checks)
                else "needs_review"
                if case.review
                else "pass"
            )
    except EvaluationError as exc:
        result["error"] = str(exc)
        if exc.execution_id:
            result["execution_id"] = exc.execution_id
        if exc.turn_finished:
            turn_active = False
            if str(exc) == "stream_errors.recursion_limit":
                result["status"] = "fail"
    except TimeoutError:
        result["error"] = "attempt_timeout"
    except (httpx.HTTPError, WebSocketException, ValueError, KeyError):
        result["error"] = "transport_error"
    result["elapsed_seconds"] = round(monotonic() - started, 3)
    append_event(output, result)
    if agent is not None:
        cleanup = "pending"
        if not turn_active:
            try:
                async with asyncio.timeout(15):
                    await server.cleanup(agent)
                cleanup = "deleted"
            except (EvaluationError, TimeoutError, httpx.HTTPError):
                cleanup = "failed"
        append_event(output, {**key, "event": "cleanup", "cleanup": cleanup})


async def run(
    servers: dict[str, TestServer],
    dataset: Dataset,
    fixtures: dict[str, dict[str, bytes]],
    versions: dict[str, ExpertVersion],
    output: Path,
    repeat: int,
    concurrency: int,
    timeout: float,
    *,
    run_id: str | None = None,
) -> None:
    run_id = run_id or uuid4().hex
    planned: list[dict[str, Any]] = [
        {
            "run_id": run_id,
            "attempt_id": uuid4().hex,
            "case_id": case.case_id,
            "case_version": case.version,
            "side": side,
            "repetition": repetition,
        }
        for case in dataset.cases
        for repetition in range(1, repeat + 1)
        for side in versions
    ]
    output.mkdir(mode=0o700, parents=True)
    meta = {
        "run_id": run_id,
        "dataset_version": dataset.version,
        "dataset_sha256": hashlib.sha256(dataset.model_dump_json().encode()).hexdigest(),
        "fixtures": {
            case: {name: hashlib.sha256(blob).hexdigest() for name, blob in files.items()}
            for case, files in fixtures.items()
        },
        "versions": {side: version_metadata(version) for side, version in versions.items()},
        "planned": planned,
    }
    (output / "run.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (output / "results.jsonl").touch()
    pending = iter(planned)
    cases = {case.case_id: case for case in dataset.cases}

    async def consume() -> None:
        for key in pending:
            case = cases[key["case_id"]]
            await _attempt(
                servers[key["side"]],
                case,
                versions[key["side"]],
                fixtures[case.case_id],
                output,
                key,
                timeout,
            )

    async with asyncio.TaskGroup() as tasks:
        for _ in range(min(concurrency, len(planned))):
            tasks.create_task(consume())
