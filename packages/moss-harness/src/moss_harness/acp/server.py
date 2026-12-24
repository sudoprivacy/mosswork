"""Expose a :class:`~moss_harness.HarnessAgent` as an ACP agent over stdio."""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import aclosing
from typing import Any
from uuid import uuid4

from acp.exceptions import RequestError

logger = logging.getLogger(__name__)

ACP_AGENT_META_KEY = "moss-harness.agent"


class _StreamTracker:
    """Correlate streamed tool fragments within one model call."""

    def __init__(self) -> None:
        self._seen_tool_ids: set[str] = set()
        self._tool_inputs: dict[str, Any] = {}

    def is_new_tool_call(self, tool_id: str) -> bool:
        if tool_id in self._seen_tool_ids:
            return False
        self._seen_tool_ids.add(tool_id)
        return True

    def tool_input_changed(self, tool_id: str, raw_input: Any) -> bool:
        if not raw_input:
            return False
        if self._tool_inputs.get(tool_id) == raw_input:
            return False
        self._tool_inputs[tool_id] = raw_input
        return True


def _extract_prompt_text(prompt: Any) -> str:
    parts: list[str] = []
    for block in prompt or []:
        text = block.get("text", "") if isinstance(block, dict) else getattr(block, "text", "")
        if text:
            parts.append(str(text))
    return "\n".join(parts)


def _tool_output_text(messages: list[Any]) -> str:
    parts: list[str] = []
    for msg in messages:
        content = msg.content if hasattr(msg, "content") else msg.get("content") if isinstance(msg, dict) else ""
        if isinstance(content, str) and content.strip():
            parts.append(content.strip())
        elif content is not None:
            parts.append(str(content))
    return "\n".join(parts)


def _chunk_to_updates(
    chunk: dict[str, Any],
    tracker: _StreamTracker,
    *,
    tool_name_buf: dict[str, str],
    tool_id_buf: dict[str, str],
) -> list[Any]:
    from acp import (
        start_tool_call,
        text_block,
        tool_content,
        update_agent_message,
        update_agent_thought,
        update_tool_call,
    )

    ctype = str(chunk.get("type") or "")
    updates: list[Any] = []

    if ctype == "token":
        text = str(chunk.get("content") or "")
        if text:
            updates.append(update_agent_message(text_block(text)))
    elif ctype == "reasoning":
        text = str(chunk.get("content") or "")
        if text:
            updates.append(update_agent_thought(text_block(text)))
    elif ctype == "tool_call_chunk":
        idx_key = f"_idx_{chunk.get('index', 0)}"
        name_frag = str(chunk.get("name") or "")
        tool_id = str(chunk.get("id") or "") or tool_id_buf.get(idx_key, "")
        if name_frag:
            tool_name_buf[idx_key] = tool_name_buf.get(idx_key, "") + name_frag
        if tool_id:
            tool_id_buf[idx_key] = tool_id
        args_frag = chunk.get("args")
        resolved_id = tool_id_buf.get(idx_key) or idx_key
        resolved_name = tool_name_buf.get(idx_key, "tool")
        if name_frag and tracker.is_new_tool_call(resolved_id):
            updates.append(
                start_tool_call(
                    resolved_id,
                    resolved_name,
                    status="in_progress",
                    raw_input=args_frag or None,
                ),
            )
            tracker.tool_input_changed(resolved_id, args_frag)
        elif args_frag and tracker.tool_input_changed(resolved_id, args_frag):
            updates.append(update_tool_call(resolved_id, raw_input=args_frag))
    elif ctype == "tool_result":
        messages = chunk.get("messages") or []
        output = _tool_output_text(messages)
        tool_id = next(iter(tool_id_buf.values()), uuid4().hex[:8])
        updates.append(
            update_tool_call(
                tool_id,
                status="completed",
                content=[tool_content(text_block(output or "(no output)"))],
            ),
        )
    return updates


async def _review_actions(conn: Any, session_id: str, request: Any, stopped: asyncio.Event) -> list[dict[str, str]]:
    """Only a live one-time decision can resume a tool interrupt."""
    from acp.schema import PermissionOption, ToolCallUpdate

    if not isinstance(request, dict):
        raise RequestError.invalid_params()
    actions = request.get("action_requests")
    configs = request.get("review_configs", [])
    if not isinstance(actions, list) or not actions or not isinstance(configs, list):
        raise RequestError.invalid_params()
    allowed: dict[str, list[str]] = {}
    for item in configs:
        if not isinstance(item, dict) or not isinstance(item.get("action_name"), str):
            raise RequestError.invalid_params()
        name = item["action_name"]
        if name in allowed or not isinstance(item.get("allowed_decisions"), list):
            raise RequestError.invalid_params()
        allowed[name] = item["allowed_decisions"]
    decisions = []
    for action in actions:
        if stopped.is_set():
            return []
        if not isinstance(action, dict) or not isinstance(action.get("args"), dict):
            raise RequestError.invalid_params()
        name = action.get("name")
        if not isinstance(name, str) or not 0 < len(name) <= 128 or name == "ask_user_question":
            raise RequestError.invalid_params()
        choices = allowed.get(name, [] if configs else ["approve", "reject"])
        if "reject" not in choices:
            raise RequestError.invalid_params()
        approved = False
        if "approve" in choices:
            raw = json.dumps(action["args"], ensure_ascii=False, allow_nan=False)
            if len(raw) > 16384:
                raise RequestError.invalid_params()
            response = await conn.request_permission(
                session_id=session_id,
                tool_call=ToolCallUpdate(tool_call_id=uuid4().hex, title=name, raw_input=raw),
                options=[
                    PermissionOption(option_id="allow_once", name="Allow once", kind="allow_once"),
                    PermissionOption(option_id="reject_once", name="Reject", kind="reject_once"),
                ],
            )
            result = response.outcome
            approved = result.outcome == "selected" and result.option_id == "allow_once"
        decisions.append({"type": "approve" if approved else "reject"})
    return decisions


class HarnessACPAgent:
    """ACP Agent implementation backed by a live :class:`~moss_harness.HarnessAgent`."""

    def __init__(self, harness: Any, *, agent_id: str = "") -> None:
        self._harness = harness
        self._agent_id = agent_id
        self._conn: Any = None
        self._sessions: dict[str, dict[str, Any]] = {}
        self._cancel_events: dict[str, asyncio.Event] = {}

    def on_connect(self, conn: Any) -> None:
        self._conn = conn

    async def initialize(
        self,
        protocol_version: int,
        client_capabilities: Any | None = None,
        client_info: Any | None = None,
        **kwargs: Any,
    ) -> Any:
        from acp.schema import AgentCapabilities, Implementation, InitializeResponse

        logger.info("ACP initialize: version=%s client=%s", protocol_version, client_info)
        return InitializeResponse(
            protocol_version=protocol_version,
            agent_capabilities=AgentCapabilities(load_session=True),
            agent_info=Implementation(
                name="moss-harness",
                title="moss-harness",
                version="0.0.0",
            ),
        )

    async def new_session(self, cwd: str, **kwargs: Any) -> Any:
        from acp.schema import NewSessionResponse

        session_id = uuid4().hex
        self._sessions[session_id] = {"cwd": cwd}
        logger.info("ACP new_session: id=%s cwd=%s", session_id, cwd)
        meta = {ACP_AGENT_META_KEY: self._agent_id} if self._agent_id else None
        return NewSessionResponse(session_id=session_id, field_meta=meta)

    async def load_session(self, cwd: str, session_id: str, **kwargs: Any) -> Any:
        from acp.schema import LoadSessionResponse

        if session_id in self._cancel_events:
            raise RequestError.invalid_params()
        if session_id in self._sessions:
            if self._sessions[session_id]["cwd"] != cwd:
                raise RequestError.invalid_params()
        else:
            # A restart must reopen the durable conversation, never mint a new
            # thread under an arbitrary caller-supplied identifier.
            saver = getattr(self._harness, "checkpointer", None)
            if not saver or not await saver.aget_tuple({"configurable": {"thread_id": session_id}}):
                raise RequestError.invalid_params()
            self._sessions[session_id] = {"cwd": cwd}
        meta = {ACP_AGENT_META_KEY: self._agent_id} if self._agent_id else None
        return LoadSessionResponse(field_meta=meta)

    async def _forward(self, chunks: Any, session_id: str, cancel_event: asyncio.Event) -> dict[str, Any] | None:
        tracker = _StreamTracker()
        tool_name_buf: dict[str, str] = {}
        tool_id_buf: dict[str, str] = {}

        pending = None
        async with aclosing(chunks):
            async for chunk in chunks:
                if cancel_event.is_set():
                    break
                if chunk.get("type") == "hitl_required":
                    if pending is not None or not isinstance(chunk.get("request"), dict):
                        raise RequestError.invalid_params()
                    pending = chunk["request"]
                    continue
                if chunk.get("type") == "error":
                    raise RequestError.internal_error()
                for update in _chunk_to_updates(chunk, tracker, tool_name_buf=tool_name_buf, tool_id_buf=tool_id_buf):
                    await self._conn.session_update(session_id=session_id, update=update)
        return pending

    async def prompt(self, prompt: Any, session_id: str, **kwargs: Any) -> Any:
        from acp.schema import PromptResponse

        if session_id not in self._sessions or session_id in self._cancel_events:
            raise RequestError.invalid_params()
        text = _extract_prompt_text(prompt)
        if not text:
            return PromptResponse(stop_reason="end_turn")

        cancel_event = asyncio.Event()
        self._cancel_events[session_id] = cancel_event
        request = {
            "messages": [{"role": "user", "content": text}],
            "thread_id": session_id,
            "source": "acp",
            **({"agent_id": self._agent_id} if self._agent_id else {}),
        }

        try:
            chunks = self._harness.stream(request)
            while not cancel_event.is_set():
                pending = await self._forward(chunks, session_id, cancel_event)
                if pending is None or cancel_event.is_set():
                    break
                decisions = await _review_actions(self._conn, session_id, pending, cancel_event)
                if cancel_event.is_set():
                    break
                chunks = self._harness.resume_hitl(session_id, decisions)
        except Exception:
            # Never return arbitrary provider or tool exceptions over the wire.
            raise RequestError.internal_error() from None
        finally:
            self._cancel_events.pop(session_id, None)

        return PromptResponse(stop_reason="cancelled" if cancel_event.is_set() else "end_turn")

    async def close_session(self, session_id: str, **kwargs: Any) -> Any:
        from acp.schema import CloseSessionResponse

        logger.info("ACP close_session: session=%s", session_id)
        await self.cancel(session_id)
        self._sessions.pop(session_id, None)
        return CloseSessionResponse()

    async def cancel(self, session_id: str, **kwargs: Any) -> None:
        logger.info("ACP cancel: session=%s", session_id)
        event = self._cancel_events.get(session_id)
        if event is not None:
            event.set()
            self._harness.cancel(session_id)


def _acp_agent_cls(harness: Any, *, agent_id: str = "") -> type:
    """Concrete ACP agent class with implementation-first MRO.

    ``acp.Agent`` is a :class:`~typing.Protocol`. Putting it *before*
    :class:`HarnessACPAgent` makes Protocol stub methods (returning
    ``None``) win lookup, so ``initialize`` / ``session/new`` serialize
    as JSON ``null`` and IDE clients (Zed, Multica, …) fail to handshake.
    Implementation must come first: ``(HarnessACPAgent, Agent)``.
    """
    from acp import Agent

    class _Agent(HarnessACPAgent, Agent):  # type: ignore[misc]
        def __init__(self) -> None:
            HarnessACPAgent.__init__(self, harness, agent_id=agent_id)

    return _Agent


async def run_harness_acp_server(harness: Any, *, agent_id: str = "") -> None:
    """Run *harness* as an ACP agent on stdio until the client disconnects."""
    from acp import run_agent

    await run_agent(_acp_agent_cls(harness, agent_id=agent_id)(), use_unstable_protocol=True)


def build_harness_acp_agent(harness: Any, *, agent_id: str = "") -> Any:
    """Build an ACP :class:`acp.Agent` wrapper around *harness* (for tests)."""
    return _acp_agent_cls(harness, agent_id=agent_id)()
