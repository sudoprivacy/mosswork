"""JSON representation of trusted execution requests across process boundaries."""

from __future__ import annotations

import json
from typing import Any

from langchain_core.messages import BaseMessage, messages_to_dict


def encode_request(request: dict[str, Any]) -> tuple[dict[str, Any], list[int]]:
    payload = dict(request)
    message_indices = []
    if isinstance(payload.get("messages"), list):
        messages = []
        for index, item in enumerate(payload["messages"]):
            if isinstance(item, BaseMessage):
                message_indices.append(index)
                item = messages_to_dict([item])[0]
            messages.append(item)
        payload["messages"] = messages
    payload = json.loads(json.dumps(payload, default=json_value))
    return payload, message_indices


def json_value(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if hasattr(value, "isoformat"):
        return value.isoformat()
    raise TypeError(f"unsupported execution event value: {type(value).__name__}")


def restore_messages(payload: dict[str, Any], indices: list[int]) -> None:
    from langchain_core.messages import messages_from_dict

    for index in indices:
        payload["messages"][index] = messages_from_dict([payload["messages"][index]])[0]
