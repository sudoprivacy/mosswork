"""Exercise the evaluation workflow, transport, and independent scoring uploads."""

import asyncio
import json
from typing import Any

import httpx
import pytest

from octop.api.routers.chat.models import UserTurnWsFrame
from octop.infra.agent_eval.online import SAMPLE
from octop.infra.agent_eval.report import read_results, write_report
from octop.infra.agent_eval.runner import append_event, read_fixtures, run
from octop.infra.agent_eval.spec import Dataset, ExpertVersion
from octop.infra.agent_eval.tracing import sync
from octop.infra.agent_eval.transport import EvaluationError, Turn
from octop.infra.agent_eval.transport import TestServer as EvalServer

FIXTURES = SAMPLE


class FakeSite(EvalServer):
    def __init__(self) -> None:
        self.agents: dict[str, ExpertVersion] = {}
        self.artifacts: dict[str, bytes] = {}
        self.opened: list[tuple[str, str, str]] = []
        self.deleted: list[str] = []

    async def create_agent(self, title: str, version: ExpertVersion) -> str:
        assert title not in self.agents
        self.agents[title] = version
        return title

    async def fixture(self, agent: str, path: str, blob: bytes) -> None:
        assert path == f"threads/thread-{agent}/orders.csv"
        assert blob.startswith(b"order_id,amount")
        assert agent not in self.artifacts

    async def thread(self, agent: str) -> str:
        return "thread-" + agent

    async def workspace(self, agent: str, thread: str) -> str:
        return f"threads/{thread}"

    async def chat(
        self, agent: str, thread: str, prompt: str, evaluation: dict[str, str], *, model: str
    ) -> Turn:
        await asyncio.sleep(0)
        frame = UserTurnWsFrame(
            thread_id=thread,
            text=prompt,
            evaluation=evaluation,  # type: ignore[arg-type]
        )
        assert frame.to_turn_body().evaluation is not None
        assert model == self.agents[agent].model
        self.opened.append((agent, thread, evaluation["attempt_id"]))
        baseline = self.agents[agent].version == "baseline-v1"
        first = evaluation["case_id"] == "sales-summary-01"
        if baseline and first:
            self.artifacts[agent] = b"order_count,total_amount\n3,60\n"
        elif first:
            self.artifacts[agent] = b"order_count\n3\n"
        else:
            raise EvaluationError("SANDBOX_MEMORY_EXHAUSTED", turn_finished=True)
        return Turn("交付完成", "execution-" + agent, 42)

    async def artifact(self, agent: str, path: str) -> bytes | None:
        assert path == f"threads/thread-{agent}/summary.csv"
        return self.artifacts.get(agent)

    async def cleanup(self, agent: str) -> None:
        self.deleted.append(agent)


@pytest.mark.asyncio
async def test_concurrent_regression_report_and_resume(tmp_path):
    dataset = Dataset.model_validate_json((FIXTURES / "dataset.json").read_bytes())
    assert len(dataset.cases) == 10
    dataset = dataset.model_copy(update={"cases": dataset.cases[:2]})
    versions = {
        side: ExpertVersion.model_validate_json((FIXTURES / f"{side}.json").read_bytes())
        for side in ("baseline", "candidate")
    }
    site = FakeSite()
    output = tmp_path / "evaluation"
    await run(
        {"baseline": site, "candidate": site},
        dataset,
        read_fixtures(dataset, FIXTURES),
        versions,
        output,
        repeat=1,
        concurrency=2,
        timeout=5,
    )
    assert len(set(site.opened)) == len(site.deleted) == 4
    rows = list(read_results(output).values())
    assert {row["status"] for row in rows} == {"pass", "fail", "infra_error"}
    report = write_report(output).read_text()
    assert "| sales-summary-01 | pass | fail | 回归 |" in report
    assert "missing columns: total_amount" in report
    assert "SANDBOX_MEMORY_EXHAUSTED" in report
    assert "运行" in report
    assert all((output / path).is_file() for row in rows for path in row["artifacts"])

    # A truncated journal append must not erase preceding evidence.
    with (output / "results.jsonl").open("ab") as stream:
        stream.write(b'{"event":"\xe8\xaf')
    assert write_report(output).read_text() == report


@pytest.mark.asyncio
async def test_interrupted_attempt_preserves_agent_and_thread_for_followup(tmp_path):
    dataset = Dataset.model_validate_json((FIXTURES / "dataset.json").read_bytes())
    dataset = dataset.model_copy(update={"cases": dataset.cases[:1]})
    versions = {
        side: ExpertVersion.model_validate_json((FIXTURES / f"{side}.json").read_bytes())
        for side in ("baseline", "candidate")
    }
    entered = asyncio.Event()

    class InterruptedSite(FakeSite):
        async def chat(self, agent, thread, prompt, evaluation, *, model):
            entered.set()
            await asyncio.Future()

    site = InterruptedSite()
    output = tmp_path / "interrupted"
    task = asyncio.create_task(
        run(
            {"baseline": site, "candidate": site},
            dataset,
            read_fixtures(dataset, FIXTURES),
            versions,
            output,
            repeat=1,
            concurrency=1,
            timeout=5,
        )
    )
    await asyncio.wait_for(entered.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    (row,) = read_results(output).values()
    assert row["agent_id"] and row["thread_id"]
    assert not site.deleted
    report = write_report(output).read_text(encoding="utf-8")
    assert "| sales-summary-01 | incomplete | incomplete |" in report
    assert "无可判定结果" in report


@pytest.mark.asyncio
async def test_trace_sync_matches_attempt_and_retries_with_same_score_id(tmp_path):
    output = tmp_path
    attempt = "a" * 32
    run_id = "b" * 32
    exact_trace = "d" * 32
    append_event(
        output,
        {
            "attempt_id": attempt,
            "run_id": run_id,
            "thread_id": "thread-a",
            "status": "pass",
            "assertions": [{"passed": True}],
            "trace_sync": "pending",
        },
    )
    with (output / "results.jsonl").open("ab") as stream:
        stream.write(b'{"event":"\xe8\xaf')
    received: list[dict[str, Any]] = []

    def handler(request):
        if request.method == "GET":
            assert request.url.params["sessionId"] == "thread-a"
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "e" * 32,
                            "sessionId": "thread-a",
                            "metadata": {"eval_attempt_id": attempt, "eval_run_id": "other"},
                        },
                        {
                            "id": exact_trace,
                            "sessionId": "thread-a",
                            "htmlPath": f"/project/test/traces/{exact_trace}",
                            "metadata": {"eval_attempt_id": attempt, "eval_run_id": run_id},
                        },
                    ]
                },
            )
        assert request.url.path == "/api/public/ingestion"
        event = json.loads(request.content)["batch"][0]
        received.append(event)
        if len(received) == 1:
            return httpx.Response(503)
        return httpx.Response(
            207, json={"errors": [], "successes": [{"id": event["id"], "status": 201}]}
        )

    async with httpx.AsyncClient(
        base_url="https://langfuse.example", transport=httpx.MockTransport(handler)
    ) as client:
        assert await sync(client, output, scores=True) == 1
        assert await sync(client, output, scores=True) == 0
        assert await sync(client, output, scores=True) == 0
    assert len(received) == 2
    assert received[0]["id"] == received[1]["id"]
    assert received[0]["body"] == received[1]["body"]
    assert received[0]["body"]["traceId"] == exact_trace
    assert read_results(output)[attempt]["trace_sync"] == "synced"
    assert read_results(output)[attempt]["trace_url"] == (
        f"https://langfuse.example/project/test/traces/{exact_trace}"
    )
