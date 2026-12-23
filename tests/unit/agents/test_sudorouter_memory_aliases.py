import json
from unittest.mock import Mock

import anthropic
import httpx
import pytest
from langchain_core.messages import HumanMessage, ToolMessage
from moss_harness.builtin.tools.memory_tools import build_memory_tools
from moss_harness.config import ModelConfig, ProviderConfig
from moss_harness.llm.factory import build_chat_model


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize(
    ("host", "model_id", "prefix"),
    [
        ("www.sudorouter.ai", "claude-sonnet-5-6", "moss_"),
        ("hk.sudorouter.ai", "claude-sonnet-5-6", "moss_"),
        ("api.anthropic.com", "claude-sonnet-5-6", ""),
        ("www.sudorouter.ai", "other-model", ""),
    ],
)
def test_memory_tools_on_wire(host, model_id, prefix, stream):
    provider = ProviderConfig(
        id="relay", base_url=f"https://{host}", api_key="test", protocol="anthropic"
    )
    model = build_chat_model(provider, ModelConfig(id=model_id))
    tools = build_memory_tools(Mock())
    bound = model.bind_tools(tools)
    requests = []
    inputs = [{"query": "memory_get"}, {"path": "atom/example.md"}]
    blocks = [
        {"type": "tool_use", "id": f"id_{i}", "name": prefix + tool.name, "input": inputs[i]}
        for i, tool in enumerate(tools)
    ]

    def respond(request):
        requests.append(json.loads(request.content))
        message = {
            "type": "message",
            "id": "msg_1",
            "role": "assistant",
            "model": model_id,
            "content": blocks,
            "stop_reason": "tool_use",
            "stop_sequence": None,
            "usage": {"input_tokens": 8, "output_tokens": 4},
        }
        if len(requests) == 2:
            return httpx.Response(
                200,
                json={
                    **message,
                    "content": [{"type": "text", "text": "OK"}],
                    "stop_reason": "end_turn",
                },
            )
        if not stream:
            return httpx.Response(200, json=message)
        events = [
            {"type": "message_start", "message": {**message, "content": [], "stop_reason": None}}
        ]
        for i, block in enumerate(blocks):
            events.extend(
                [
                    {
                        "type": "content_block_start",
                        "index": i,
                        "content_block": {**block, "input": {}},
                    },
                    {
                        "type": "content_block_delta",
                        "index": i,
                        "delta": {
                            "type": "input_json_delta",
                            "partial_json": json.dumps(block["input"]),
                        },
                    },
                    {"type": "content_block_stop", "index": i},
                ]
            )
        events.extend(
            [
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "tool_use", "stop_sequence": None},
                    "usage": {"output_tokens": 4},
                },
                {"type": "message_stop"},
            ]
        )
        body = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)
        return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        model.__dict__["_client"] = anthropic.Client(**model._client_params, http_client=http)
        prompt = HumanMessage(content="hi?")
        if stream:
            chunks = iter(bound.stream([prompt]))
            reply = next(chunks)
            for chunk in chunks:
                reply += chunk
        else:
            reply = bound.invoke([prompt])
        assert [t["name"] for t in requests[0]["tools"]] == [b["name"] for b in blocks]
        assert [c["name"] for c in reply.tool_calls] == [t.name for t in tools]
        assert [c["args"] for c in reply.tool_calls] == inputs
        results = [
            ToolMessage(content="memory_get", tool_call_id=c["id"]) for c in reply.tool_calls
        ]
        assert bound.invoke([prompt, reply, *results]).content == "OK"
        history = requests[1]["messages"]
        calls = [b for b in history[1]["content"] if b["type"] == "tool_use"]
        assert [(c["name"], c["id"], c["input"]) for c in calls] == [
            (b["name"], b["id"], b["input"]) for b in blocks
        ]
        assert [r["tool_use_id"] for r in history[2]["content"]] == [b["id"] for b in blocks]
        assert all(r["content"] == "memory_get" for r in history[2]["content"])
