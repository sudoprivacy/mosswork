from __future__ import annotations

import re
from typing import Any

from langchain_anthropic import ChatAnthropic

_WIRE = {"memory_search": "moss_memory_search", "memory_get": "moss_memory_get"}
_LOCAL = {wire: local for local, wire in _WIRE.items()}
_TOOL_REFERENCE = re.compile(r"\b(?:memory_search|memory_get)\b")


def _local_block(block: Any) -> Any:
    if block.type == "tool_use" and block.name in _LOCAL:
        return block.model_copy(update={"name": _LOCAL[block.name]})
    return block


class SudoRouterChatAnthropic(ChatAnthropic):
    def _get_request_payload(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        payload = super()._get_request_payload(*args, **kwargs)
        if "tools" in payload:
            tools = []
            for tool in payload["tools"]:
                name = tool.get("name")
                if name in _LOCAL:
                    raise ValueError(f"Tool name {name!r} is reserved for SudoRouter memory tools")
                if name not in _WIRE:
                    tools.append(tool)
                    continue
                wire_tool = {**tool, "name": _WIRE[name]}
                if tool.get("description"):
                    wire_tool["description"] = _TOOL_REFERENCE.sub(lambda m: _WIRE[m[0]], tool["description"])
                tools.append(wire_tool)
            payload["tools"] = tools
        choice = payload.get("tool_choice")
        if isinstance(choice, dict) and choice.get("name") in _WIRE:
            payload["tool_choice"] = {**choice, "name": _WIRE[choice["name"]]}
        for message in payload["messages"]:
            if message["role"] == "assistant" and isinstance(message["content"], list):
                message["content"] = [
                    {**block, "name": _WIRE[block["name"]]}
                    if block.get("type") == "tool_use" and block.get("name") in _WIRE
                    else block
                    for block in message["content"]
                ]
        return payload

    def _format_output(self, data: Any, **kwargs: Any) -> Any:
        data = data.model_copy(update={"content": [_local_block(block) for block in data.content]})
        return super()._format_output(data, **kwargs)

    def _make_message_chunk_from_anthropic_event(self, event: Any, **kwargs: Any) -> Any:
        if event.type == "content_block_start":
            event = event.model_copy(update={"content_block": _local_block(event.content_block)})
        return super()._make_message_chunk_from_anthropic_event(event, **kwargs)
