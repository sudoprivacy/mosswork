import asyncio
import json
import os
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.runnables import RunnableLambda
from moss_harness.llm.factory import ChatModelFactory

from octop.api.app import build_app
from tests.support.app import mosswork_client, write_mosswork_config
from tests.support.auth import auth_header, bootstrap_admin, seed_openai_provider

BASE = "/api/admin/agent-eval/workbench"
ROOT = Path(os.environ.get("MOSSWORK_WORKBENCH_ROOT", "output/workbench")).resolve()


async def test_workbench_assignments(tmp_mosswork_home):
    async with mosswork_client(tmp_mosswork_home) as (api, _):
        await bootstrap_admin(api, tmp_mosswork_home)
        headers = await auth_header(api)
        assert (await api.get(BASE + "/datasets")).status_code == 401
        for ids in ([], ["a", "b", "c"], ["a", "a"]):
            response = await api.post(
                BASE + "/runs",
                headers=headers,
                json={
                    "dataset_revision": "v2",
                    "task_ids": ["email-000"],
                    "assignments": [{"task_id": "email-000", "agent_ids": ids}],
                },
            )
            assert response.status_code == 422


@pytest.mark.skipif(not (ROOT / ".venv").is_dir(), reason="WorkBench checkout required")
@pytest.mark.parametrize("distributed", [False, True])
async def test_workbench_two_experts(tmp_mosswork_home, monkeypatch, distributed):
    monkeypatch.setenv("MOSSWORK_WORKBENCH_ROOT", str(ROOT))
    write_mosswork_config(tmp_mosswork_home, enable_api_docs=True)
    started = asyncio.Event()
    seen = set()

    async def reply(messages):
        if isinstance(messages[-1], ToolMessage):
            assert "deleted" in messages[-1].content.lower()
            return AIMessage(content="Done")
        if messages[-1].content == "Cancel my first meeting on December 13":
            return AIMessage(content="Skipped")
        expert = "first" if "first expert" in messages[0].content else "second"
        seen.add(expert)
        if len(seen) == 2:
            started.set()
        await asyncio.wait_for(started.wait(), 10)
        return AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "calendar_delete_event",
                    "id": expert,
                    "args": {"event_id": "00000256" if expert == "first" else "00000100"},
                }
            ],
        )

    async with mosswork_client(tmp_mosswork_home, patch_llm=False) as (api, server):
        await bootstrap_admin(api, tmp_mosswork_home)
        headers = await auth_header(api)
        await seed_openai_provider(api, headers)
        ids = []
        for name in ("first", "second"):
            response = await api.post(
                "/api/agents",
                headers=headers,
                json={
                    "name": name,
                    "system_prompt": name + " expert",
                    "default_model": "openai/gpt-4o",
                    "template_name": "general-assistant",
                },
            )
            response.raise_for_status()
            ids.append(response.json()["agent_id"])
        model = FakeListChatModel(responses=["unused"])

        def bind_tools(self, tools, **kwargs):
            assert {tool.name for tool in tools} == {tool["model_name"] for tool in specs}
            return RunnableLambda(reply)

        monkeypatch.setattr(FakeListChatModel, "bind_tools", bind_tools)
        monkeypatch.setattr(ChatModelFactory, "get_chat_model", lambda *args, **kwargs: model)
        if distributed:
            app: FastAPI = api._mosswork_app
            with monkeypatch.context() as patch:
                patch.setattr(server, "role", "worker")
                worker = build_app(server)
            app.state.runtime_client = httpx.AsyncClient(transport=httpx.ASGITransport(app=worker))

            async def route(path, method, user, query, headers, token):
                assert path.split("/")[3] in {*ids, "main"}
                return str(api.base_url).rstrip("/"), "test-grant"

            app.state.workbench_route = route
            listed = (await api.get(BASE + "/experts", headers=headers)).json()
            assert set(ids) <= {row["agent_id"] for row in listed if row["available"]}
        data = (await api.get(BASE + "/datasets", headers=headers)).json()
        tools_url = f"{BASE}/datasets/{data['revision']}/tools"
        assert (await api.get(tools_url)).status_code == 401
        assert (await api.get(BASE + "/datasets/missing/tools", headers=headers)).status_code == 404
        specs = (await api.get(tools_url, headers=headers)).json()
        assert len(specs) == 27
        by_name = {tool["name"]: tool for tool in specs}
        assert by_name["calendar.delete_event"]["writes"]
        assert "event_id" in by_name["calendar.delete_event"]["parameters"]["properties"]
        assert not by_name["email.search_emails"]["writes"]
        assert (await api.get("/api/docs", headers=headers)).status_code == 200
        schema = (await api.get("/api/openapi.json", headers=headers)).json()
        route = schema["paths"][BASE + "/datasets/{revision}/tools"]["get"]
        assert route["summary"] and "ToolSpec" in str(route["responses"]["200"])
        assert sum(category["count"] for category in data["categories"]) == 690
        url = f"{BASE}/datasets/{data['revision']}/tasks"
        page = (
            await api.get(
                url, headers=headers, params={"category": "calendar", "q": "calendar-000"}
            )
        ).json()
        assert page["total"] == 1
        assert "outcome" not in page["items"][0]
        analytics = f"{BASE}/datasets/{data['revision']}/analytics"
        assert (await api.get(analytics)).status_code == 401
        days = (await api.get(analytics, headers=headers)).json()
        assert (
            sum(day["total_visits"] for day in days)
            == len((ROOT / "data/processed/analytics_data.csv").read_text().splitlines()) - 1
        )
        assert all(day["user_engaged"] <= day["total_visits"] for day in days)
        body = {
            "dataset_revision": data["revision"],
            "task_ids": ["calendar-001", "calendar-000"],
            "assignments": [
                {"task_id": "calendar-001", "agent_ids": ids[:1]},
                {"task_id": "calendar-000", "agent_ids": ids},
            ],
        }
        response = await api.post(BASE + "/runs", headers=headers, json=body)
        assert response.status_code == 202, response.text
        run = BASE + "/runs/" + response.json()["run_id"]
        async with asyncio.timeout(40):
            while True:
                snapshot = (await api.get(run, headers=headers)).json()
                if snapshot["state"] != "running":
                    break
                await asyncio.sleep(0.1)
        assert snapshot["state"] == "completed"
        if distributed:
            await app.state.runtime_client.aclose()
        events = list(map(json.loads, snapshot["journal"].splitlines()))
        for agent_id in ids:
            trace = [
                e for e in events if e["agent_id"] == agent_id and e["task_id"] == "calendar-000"
            ]
            assert [e["event"] for e in trace] == ["started", "tool", "verifying", "finished"]
            assert trace[1]["step"]["tool"] == "calendar.delete_event"
            assert trace[1]["step"]["deleted"] is True
            assert trace[1]["step"]["model_name"] == "calendar_delete_event"
            assert trace[1]["step"]["writes"]
            assert "deleted" in trace[1]["step"]["output_preview"]
            result = trace[-1]
            assert result["thread_id"] == result["attempt_id"]
            assert len(result["model_replies"]) == 2
            session = BASE + "/sessions/" + result["thread_id"]
            assert (await api.get(session)).status_code == 401
            display = (await api.get(session, headers=headers)).json()
            assert display["task_hash"] == page["items"][0]["task_hash"]
            assert display["steps"] == [trace[1]["step"]]
            assert display["revision"] == data["revision"]
            path = f"/api/agents/{agent_id}/threads"
            threads = (await api.get(path, headers=headers)).json()
            assert any(t["thread_id"] == result["thread_id"] for t in threads)
            history = (
                await api.get(path + "/" + result["thread_id"] + "/history", headers=headers)
            ).json()
            assert [m["role"] for m in history["messages"]] == [
                "user",
                "assistant",
                "tool",
                "assistant",
            ]
            assert history["messages"][2]["content"][0]["id"] in {"first", "second"}
        rows = {
            r["agent_id"]: r
            for r in map(json.loads, snapshot["journal"].splitlines())
            if r["event"] == "finished" and r["task_id"] == "calendar-000"
        }
        assert rows[ids[0]]["status"] == "pass", rows
        assert rows[ids[1]]["status"] == "fail"
        assert rows[ids[1]]["unwanted_side_effects"]
        assert (await api.get(run + "/files/predictions.csv", headers=headers)).status_code == 200


@pytest.mark.skipif(not (ROOT / ".venv").is_dir(), reason="WorkBench checkout required")
async def test_workbench_email_trace():
    from octop.infra.agent_eval.workbench.adapter import sandbox
    from octop.infra.agent_eval.workbench.catalog import WorkBenchCatalog

    catalog = WorkBenchCatalog(ROOT)
    task = catalog.get_task("email-001")
    assert task is not None
    steps = []

    async def progress(event):
        steps.append(event["step"])

    async with sandbox(catalog) as worker:
        setup = await worker.receive()
        tools = {spec["name"]: worker.tool(spec, progress) for spec in setup["tools"]}
        await tools["company_directory.find_email_address"].ainvoke({"name": "Sofia"})
        address = steps[0]["addresses"][0]
        await tools["email.search_emails"].ainvoke({"query": address})
        email = next(item for item in steps[1]["matches"] if item["inbox"])
        assert email["id"] == "00000438"
        await tools["email.delete_email"].ainvoke({"email_id": email["id"]})
        assert steps[2]["deleted"] is True
        await tools["email.delete_email"].ainvoke({"email_id": 123})
        await tools["email.delete_email"].ainvoke({"wrong_key": "123"})
        assert steps[3]["rejected"] and steps[4]["rejected"]
        assert steps[3]["output_preview"] == "Use string arguments"
        assert (await worker.verify(task))["correct"]
