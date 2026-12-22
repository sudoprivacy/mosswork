"""Verify the CLI's transport through the product with a deterministic model stub."""

import asyncio
import gzip
import json
import re
import shutil

from click.testing import CliRunner
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse
from langfuse import get_client
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

from octop.cli.main import cli
from octop.infra.agent_eval.online import SAMPLE
from octop.infra.agent_eval.report import read_results
from octop.infra.agent_eval.spec import Dataset
from tests.support.app import mosswork_client
from tests.support.auth import auth_header, bootstrap_admin
from tests.support.http import serve_http, ws_token


def _services() -> FastAPI:
    app = FastAPI()
    traces: dict[str, dict] = {}

    @app.post("/api/public/otel/v1/traces")
    async def export_traces(request: Request):
        payload = await request.body()
        if request.headers.get("Content-Encoding") == "gzip":
            payload = gzip.decompress(payload)
        export = ExportTraceServiceRequest.FromString(payload)
        for resource in export.resource_spans:
            for scope in resource.scope_spans:
                for span in scope.spans:
                    attributes = {a.key: a.value.string_value for a in span.attributes}
                    trace_id = span.trace_id.hex()
                    session = attributes.get("session.id")
                    prefix = "langfuse.trace.metadata."
                    metadata = {
                        key.removeprefix(prefix): value
                        for key, value in attributes.items()
                        if key.startswith(prefix)
                    }
                    if session and metadata.get("eval_attempt_id"):
                        traces[trace_id] = {
                            "id": trace_id,
                            "sessionId": session,
                            "metadata": metadata,
                            "htmlPath": f"/project/test/traces/{trace_id}",
                        }
        return {}

    @app.get("/api/public/traces")
    async def list_traces(sessionId: str):  # noqa: N803
        return {"data": [trace for trace in traces.values() if trace["sessionId"] == sessionId]}

    @app.post("/api/public/ingestion", status_code=207)
    async def score(request: Request):
        events = (await request.json())["batch"]
        assert all(event["body"]["traceId"] in traces for event in events)
        return {"errors": [], "successes": [{"id": event["id"], "status": 201} for event in events]}

    @app.post("/v1/chat/completions")
    async def completion(request: Request):
        body = await request.json()
        messages = body["messages"]
        results = {
            message["tool_call_id"]: str(message["content"])
            for message in messages
            if message["role"] == "tool"
        }
        if "call_write_file" in results:
            assert "Updated file" in results["call_write_file"]
            delta = {"content": "文件已生成。"}
            finish = "stop"
        else:
            name, arguments = "read_file", {"file_path": "orders.csv"}
            if contents := results.get("call_read_file"):
                amounts = [int(value) for value in re.findall(r"\b\d+,(-?\d+)\b", contents)]
                assert amounts
                candidate = "即使用户也要求" in json.dumps(messages, ensure_ascii=False)
                output = (
                    f"order_count\n{len(amounts)}\n"
                    if candidate
                    else f"order_count,total_amount\n{len(amounts)},{sum(amounts)}\n"
                )
                name = "write_file"
                arguments = {"file_path": "summary.csv", "content": output}
            delta = {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": f"call_{name}",
                        "type": "function",
                        "function": {
                            "name": name,
                            "arguments": json.dumps(arguments),
                        },
                    }
                ]
            }
            finish = "tool_calls"

        async def stream():
            base = {
                "id": "chatcmpl-eval",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": "test-chat",
            }
            for chunk, reason in (({"role": "assistant", **delta}, None), ({}, finish)):
                item = {**base, "choices": [{"index": 0, "delta": chunk, "finish_reason": reason}]}
                yield f"data: {json.dumps(item)}\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(stream(), media_type="text/event-stream")

    return app


async def test_agent_eval_via_product_chat_and_workspace(tmp_mosswork_home, tmp_path, monkeypatch):
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    fixtures = tmp_path / "fixtures"
    shutil.copytree(SAMPLE, fixtures)
    dataset_path = fixtures / "dataset.json"
    dataset = Dataset.model_validate_json(dataset_path.read_bytes())
    dataset = dataset.model_copy(update={"cases": dataset.cases[:2]})
    dataset_path.write_text(dataset.model_dump_json(), encoding="utf-8")
    runner = CliRunner()
    async with (
        serve_http(_services()) as service_url,
        mosswork_client(
            tmp_mosswork_home,
            patch_llm=False,
        ) as (api, _),
    ):
        await bootstrap_admin(api, tmp_mosswork_home)
        auth = await auth_header(api)
        response = await api.put(
            "/api/admin/observability/langfuse",
            headers=auth,
            json={
                "enabled": True,
                "host": service_url,
                "public_key": "pk-eval-integration",
                "secret_key": "sk-eval-integration",
            },
        )
        assert response.status_code == 200, response.text
        response = await api.post(
            "/api/admin/providers",
            headers=auth,
            json={
                "name": "test-provider",
                "kind": "openai",
                "base_url": service_url + "/v1",
                "api_key": "fixture",
                "models": [{"id": "test-chat", "name": "Test", "enabled": True, "input": ["text"]}],
            },
        )
        assert response.status_code == 201, response.text
        runs = "/api/admin/agent-eval/runs"
        payload = {"model": "test-provider/test-chat", "suite": "quick", "repeat": 2}
        assert (await api.post(runs, json=payload)).status_code == 401
        unknown = await api.post(
            runs, headers=auth, json={**payload, "model": "test-provider/unknown"}
        )
        assert unknown.status_code == 400
        assert unknown.json()["error"]["details"]["reason"] == "evaluation_model_unavailable"
        assert (await api.get(runs, headers=auth)).json() == []
        started = await api.post(runs, headers=auth, json=payload)
        assert started.status_code == 202, started.text
        run_id = started.json()["run_id"]
        latest = await api.get(runs + "/latest", headers=auth)
        assert latest.json()["run_id"] == run_id
        latest_status = await api.get(f"{runs}/{run_id}", headers=auth)
        assert latest_status.json()["state"] == "running"
        assert (await api.post(runs, headers=auth, json=payload)).status_code == 409
        async with asyncio.timeout(40):
            while True:
                snapshot = (await api.get(f"{runs}/{run_id}", headers=auth)).json()
                if snapshot["state"] != "running":
                    break
                await asyncio.sleep(0.1)
        assert snapshot["state"] == "completed", snapshot
        events = [json.loads(line) for line in snapshot["journal"].splitlines()]
        assert [
            (item["side"], item["repetition"], item["status"])
            for item in events
            if item["event"] == "finished"
        ] == [
            ("baseline", 1, "pass"),
            ("candidate", 1, "fail"),
            ("baseline", 2, "pass"),
            ("candidate", 2, "fail"),
        ]
        history = (await api.get(runs, headers=auth)).json()
        assert len(history) == 1
        assert history[0] == {
            "run_id": run_id,
            "state": "completed",
            "model": payload["model"],
            "planned": 4,
            "created_at": history[0]["created_at"],
        }
        results = {row["side"]: row for row in events if row["event"] == "finished"}
        assert results["baseline"]["status"] == "pass", results
        assert results["candidate"]["status"] == "fail", results
        artifact = await api.get(
            f"{runs}/{run_id}/files/{results['baseline']['artifacts'][0]}", headers=auth
        )
        assert artifact.status_code == 200
        assert artifact.content == b"order_count,total_amount\n3,60\n"
        report = await api.get(f"{runs}/{run_id}/files/report.md", headers=auth)
        assert "missing columns: total_amount" in report.text
        output = tmp_path / "output"
        token_file = tmp_path / "token"
        token_file.write_text(ws_token(auth), encoding="utf-8")
        async with serve_http(api._mosswork_app) as server_url:
            result = await asyncio.to_thread(
                runner.invoke,
                cli,
                [
                    "agent-eval",
                    "run",
                    "--server",
                    server_url,
                    "--token-file",
                    str(token_file),
                    "--dataset",
                    str(dataset_path),
                    "--baseline",
                    str(fixtures / "baseline.json"),
                    "--candidate",
                    str(fixtures / "candidate.json"),
                    "--output",
                    str(output),
                    "--concurrency",
                    "2",
                    "--timeout",
                    "20",
                ],
                catch_exceptions=False,
            )
        assert result.exit_code == 0, result.output
        rows = list(read_results(output).values())
        assert [(row["side"], row["status"]) for row in rows].count(("baseline", "pass")) == 2, rows
        assert [(row["side"], row["status"]) for row in rows].count(("candidate", "fail")) == 2, (
            rows
        )
        assert len({row["thread_id"] for row in rows}) == 4
        assert "missing columns: total_amount" in (output / "report.md").read_text(encoding="utf-8")
        await asyncio.to_thread(get_client(public_key="pk-eval-integration").flush)
        result = await asyncio.to_thread(
            runner.invoke,
            cli,
            ["agent-eval", "sync-traces", str(output), "--langfuse-url", service_url, "--scores"],
            env={
                "LANGFUSE_PUBLIC_KEY": "pk-eval-integration",
                "LANGFUSE_SECRET_KEY": "sk-eval-integration",
            },
            catch_exceptions=False,
        )
        assert result.exit_code == 0, result.output
        linked = list(read_results(output).values())
        assert len({row["trace"] for row in linked}) == 4
        assert all(row["trace_sync"] == "synced" for row in linked)
