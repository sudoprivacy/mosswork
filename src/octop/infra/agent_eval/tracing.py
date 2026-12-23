"""Associate local attempts with Langfuse and retry score uploads independently."""

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, uuid5

import httpx

from octop.infra.agent_eval.report import read_results
from octop.infra.agent_eval.runner import append_event


async def _lookup(client: httpx.AsyncClient, row: dict[str, Any]) -> tuple[str, str | None] | None:
    response = await client.get(
        "/api/public/traces", params={"sessionId": row["thread_id"], "limit": 50}
    )
    response.raise_for_status()
    traces = []
    for trace in response.json()["data"]:
        if trace.get("sessionId") != row["thread_id"]:
            continue
        metadata = trace.get("metadata") or {}
        if isinstance(metadata, str):
            metadata = json.loads(metadata)
        if (
            isinstance(metadata, dict)
            and metadata.get("eval_attempt_id") == row["attempt_id"]
            and metadata.get("eval_run_id") == row["run_id"]
        ):
            traces.append(trace)
    if len(traces) != 1:
        return None
    trace_id = traces[0]["id"]
    if not isinstance(trace_id, str) or not re.fullmatch(r"[a-fA-F0-9]{32}", trace_id):
        return None
    path = traces[0].get("htmlPath")
    url = None
    if isinstance(path, str) and re.fullmatch(rf"/project/[A-Za-z0-9_-]+/traces/{trace_id}", path):
        url = str(client.base_url.join(path))
    return trace_id, url


async def sync(client: httpx.AsyncClient, output: Path, *, scores: bool) -> int:
    # Remove an interrupted append before writing any new synchronization events.
    with (output / "results.jsonl").open("rb+") as stream:
        complete = 0
        for line in stream:
            if not line.endswith(b"\n"):
                stream.truncate(complete)
                break
            complete += len(line)
    pending = 0
    for row in read_results(output).values():
        if not row.get("thread_id"):
            continue
        state = row.get("trace_sync")
        has_scores = bool(row.get("assertions"))
        if state == "synced" or (state == "linked" and not (scores and has_scores)):
            continue
        trace = row.get("trace")
        trace_url = row.get("trace_url")
        try:
            if not trace and (match := await _lookup(client, row)):
                trace, trace_url = match
            state = "linked" if trace else "pending"
            if trace and scores and has_scores:
                batch = []
                timestamp = datetime.now(UTC).isoformat()
                for index, assertion in enumerate(row["assertions"], 1):
                    name = f"eval.assertion.{index}"
                    score_id = str(
                        uuid5(NAMESPACE_URL, f"mosswork-eval:{row['attempt_id']}:{name}")
                    )
                    batch.append(
                        {
                            "id": score_id,
                            "type": "score-create",
                            "timestamp": timestamp,
                            "body": {
                                "id": score_id,
                                "traceId": trace,
                                "name": name,
                                "value": int(assertion["passed"]),
                                "dataType": "BOOLEAN",
                            },
                        }
                    )
                response = await client.post("/api/public/ingestion", json={"batch": batch})
                response.raise_for_status()
                acknowledgement = response.json()
                confirmed = {item["id"] for item in acknowledgement["successes"]}
                state = (
                    "synced"
                    if not acknowledgement["errors"] and confirmed == {item["id"] for item in batch}
                    else "pending"
                )
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            state = "pending"
        if state == "pending":
            pending += 1
        append_event(
            output,
            {
                "event": "trace_sync",
                "attempt_id": row["attempt_id"],
                "trace": trace,
                "trace_url": trace_url,
                "trace_sync": state,
            },
        )
    return pending
