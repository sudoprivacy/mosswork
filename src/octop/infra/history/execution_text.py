"""Read legacy completed text turns from corroborated, owner-scoped execution receipts."""

from __future__ import annotations

import json
from collections.abc import Iterator
from itertools import islice
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, message_to_dict

from octop.infra.db.repos.history_gaps import already_projected, completed_text_gaps
from octop.infra.db.repos.thread_messages import ThreadMessageRow


def _original_text(run: dict[str, Any]) -> str | None:
    request = json.loads(run["request_json"])
    match request:
        case {
            "mode": "harness",
            "message_indices": [],
            "request": {"messages": [{"role": "user", "content": str(text)}]},
        }:
            turn = {"thread_id": run["thread_id"], "messages": [{"role": "user", "content": text}]}
            if len(request) == 3 and request["request"] in (
                turn,
                {**turn, "user": str(run["user_id"])},
            ):
                return text
    return None


def _confirmed_turn(services: Any, run: dict[str, Any]) -> list[ThreadMessageRow]:
    text = _original_text(run)
    if not text or run["state"] != "completed" or run["operation"] != "chat":
        return []
    identity = run["run_id"]
    after = 0
    tokens: list[str] = []
    snapshot: Any = None
    trailing: list[dict[str, Any]] = []
    while after < run["event_seq"]:
        events = services.execution_repo.events(
            identity, user=run["user_id"], after=after, limit=16
        )
        if not events:
            return []
        for event in events:
            after += 1
            payload = event["payload"]
            if (
                event["seq"] != after
                or event["run_id"] != identity
                or not isinstance(payload, dict)
            ):
                return []
            kind = payload.get("type")
            if after in (1, 2):
                if (event["event_key"], kind, payload.get("state")) != (
                    ("admitted", "execution.state", "queued")
                    if after == 1
                    else ("claimed", "execution.state", "running")
                ):
                    return []
            elif after == run["event_seq"]:
                if (event["event_key"], kind, payload.get("state")) != (
                    "terminal",
                    "execution.state",
                    "completed",
                ) or payload.get("frames") not in (
                    [],
                    [{"type": "done"}],
                    [{"type": "done", "thread_id": run["thread_id"]}],
                ):
                    return []
            elif kind == "execution.claim" and event["event_key"].startswith("attempt."):
                continue
            elif kind == "execution.frames" and isinstance(payload.get("frames"), list):
                for frame in payload["frames"]:
                    if not isinstance(frame, dict) or any(
                        frame.get(field, run[field]) != run[field]
                        for field in ("agent_id", "thread_id", "user_id")
                    ):
                        return []
                    match frame:
                        case {"type": "token", "content": str(piece)}:
                            tokens.append(piece)
                        case {"type": "state_snapshot", "data": {"messages": list(messages)}}:
                            snapshot = messages
                            trailing.clear()
                        case {"type": "state_update", "data": {"messages": list(messages)}}:
                            trailing.extend(messages)
                        case {"type": "state_update" | "usage"}:
                            continue
                        case _:
                            return []
            else:
                return []
    if not snapshot or len(snapshot) < 2:
        return []
    human, assistant = snapshot[-2:]
    if not isinstance(human, dict) or not isinstance(assistant, dict):
        return []
    if any(
        not isinstance(message, dict)
        or not any(
            (message.get("id"), message.get("type"), message.get("content"))
            == (source.get("id"), source.get("type"), source.get("content"))
            for source in (human, assistant)
        )
        for message in trailing
    ):
        return []
    reply = "".join(tokens)
    if (
        not reply.strip()
        or (
            human.get("type"),
            human.get("content"),
            assistant.get("type"),
            assistant.get("content"),
        )
        != ("human", text, "ai", reply)
        or assistant.get("tool_calls")
        or assistant.get("invalid_tool_calls")
    ):
        return []
    human_id, assistant_id = human.get("id"), assistant.get("id")
    if (
        not isinstance(human_id, str)
        or not isinstance(assistant_id, str)
        or not human_id
        or not assistant_id
        or human_id == assistant_id
    ):
        return []
    user_key, reply_key = f"execution:{identity}:user", f"execution:{identity}:assistant"
    if already_projected(
        services.db, run["thread_id"], (human_id, assistant_id, user_key, reply_key)
    ):
        return []
    pair = [HumanMessage(content=text, id=user_key), AIMessage(content=reply, id=reply_key)]
    return [
        ThreadMessageRow(0, msg.id, msg.type, json.dumps(message_to_dict(msg)), timestamp)
        for msg, timestamp in zip(pair, (run["created_at"], run["updated_at"]), strict=True)
    ]


def history_page(
    services: Any, user: int, agent: str, thread: str, limit: int, offset: int
) -> tuple[list[ThreadMessageRow], bool]:
    projection = services.thread_message_repo
    head = projection.head(thread)
    gaps = completed_text_gaps(services.db, user, agent, thread)
    if not gaps:
        rows, more = projection.page(thread, limit=limit, offset=offset)
        return rows, bool(more)

    def descending() -> Iterator[ThreadMessageRow]:
        high = head
        for run_id, slot in [*gaps, ("", 0)]:
            while high > slot:
                batch = projection.range_page(thread, slot, high, 64)
                if not batch:
                    break
                yield from batch
                high = batch[-1].seq - 1
            if run_id:
                run = services.execution_repo.get(run_id, user=user)
                if run and (run["agent_id"], run["thread_id"]) == (agent, thread):
                    try:
                        pair = _confirmed_turn(services, run)
                    except json.JSONDecodeError:
                        continue
                    yield from reversed(pair)

    page = list(islice(descending(), offset, offset + limit + 1))
    return list(reversed(page[:limit])), len(page) > limit
