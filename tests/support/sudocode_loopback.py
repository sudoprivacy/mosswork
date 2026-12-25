"""Run the installed scode against a loopback-only streaming provider."""

import asyncio
import json
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse

from tests.support.http import chat_ws_path, ws_connect


def write_profile(profile: Path, url: str) -> None:
    assert url.startswith("http://127.0.0.1:")
    model = "claude-opus-5"
    profile.mkdir(exist_ok=True, parents=True)
    config = {
        "streaming": True,
        "auth_modes": {"api-key": {"anthropic": {"baseUrl": url, "apiKey": "fixture"}}},
        "models": {
            model: {
                "alias": model,
                "name": "Local test fixture",
                "input": ["text"],
                "providers": {"api-key": {"provider": "anthropic", "model": "claude-opus-4-6"}},
            }
        },
    }
    (profile / "sudocode.json").write_text(json.dumps(config))


def model_app(requests: list[dict[str, Any]], *, tool=None) -> FastAPI:
    app = FastAPI()

    @app.post("/v1/messages")
    async def complete(request: Request) -> StreamingResponse:
        body = await request.json()
        requests.append(body)
        last = json.dumps(body["messages"][-1])
        count = len(requests)

        def event(kind: str, **data: Any) -> str:
            return f"event: {kind}\ndata: {json.dumps({'type': kind, **data})}\n\n"

        async def reply():
            yield event(
                "message_start",
                message={
                    "id": f"msg_{count}",
                    "type": "message",
                    "role": "assistant",
                    "model": body["model"],
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 10, "output_tokens": 0},
                },
            )
            call = tool(body) if tool else None
            if call:
                name, arguments = ("Skill", {"skill": call}) if isinstance(call, str) else call
                yield event(
                    "content_block_start",
                    index=0,
                    content_block={
                        "type": "tool_use",
                        "name": name,
                        "id": f"tool-{count}",
                        "input": {},
                    },
                )
                yield event(
                    "content_block_delta",
                    index=0,
                    delta={
                        "type": "input_json_delta",
                        "partial_json": json.dumps(arguments),
                    },
                )
                yield event("content_block_stop", index=0)
                yield event(
                    "message_delta",
                    delta={"stop_reason": "tool_use", "stop_sequence": None},
                    usage={"output_tokens": 5},
                )
                yield event("message_stop")
                return
            yield event("content_block_start", index=0, content_block={"type": "text", "text": ""})
            for part in ["Local stream ", f"reply {count}"]:
                yield event(
                    "content_block_delta", index=0, delta={"type": "text_delta", "text": part}
                )
                await asyncio.sleep(0.2)
            if "hold-turn" in last:
                await asyncio.sleep(40)
            yield event("content_block_stop", index=0)
            yield event(
                "message_delta",
                delta={"stop_reason": "end_turn", "stop_sequence": None},
                usage={"output_tokens": 5},
            )
            yield event("message_stop")

        return StreamingResponse(reply(), media_type="text/event-stream")

    return app


def deep_profile(path, url):
    assert url.startswith("http://127.0.0.1:")
    path.mkdir(parents=True)
    config = {
        "providers": [
            {
                "id": "fixture",
                "protocol": "anthropic",
                "base_url": url,
                "api_key": "fixture",
                "models": [{"id": "claude-sonnet-4-5"}],
            }
        ],
        "default_model": "fixture/claude-sonnet-4-5",
    }
    (path / "deepagent.json").write_text(json.dumps(config))
    return path


async def reviewed_skill_turn(client, agent, auth, thread, text, key) -> bool:
    """Allow just this fixture's Skill lookup, even when testing withdrawal."""
    async with ws_connect(client._mosswork_app, chat_ws_path(agent, auth) + "&tool_review=1") as ws:
        await ws.send_json({"type": "user_turn", "thread_id": thread, "text": text})
        approved = False
        while True:
            frame = await ws.receive_json(timeout=15)
            assert frame["type"] != "error"
            if frame["type"] == "done":
                return approved
            if frame["type"] == "tool_review":
                assert frame["thread_id"] == thread and key in frame["input"]
                assert not approved and "allow_once" in frame["choices"]
                approved = True
                await ws.send_json(
                    {
                        "type": "tool_review_decision",
                        "thread_id": thread,
                        "review_id": frame["review_id"],
                        "choice": "allow_once",
                    }
                )
