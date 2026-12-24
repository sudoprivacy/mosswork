"""ACP conversation on connected streams, independent of how the engine is hosted."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import AsyncExitStack, suppress
from typing import Any

from acp.connection import Connection, StreamDirection, StreamEvent
from acp.exceptions import RequestError

from octop import __version__
from octop.infra.db.repos.acp import Engine
from octop.infra.native_host.acp_protocol import (
    HOST_CONTEXT_METHOD,
    MEMORY_CAPABILITY,
    MEMORY_METHOD,
    host_context_meta,
    matches_session,
    supports_engine_observation,
    supports_host_context,
    supports_session_close,
    supports_session_load,
    text_prompt,
)

from .operation_review import OperationReview

HostContext = Callable[[bool], Awaitable[str]]
HostSkill = Callable[[str], Awaitable[str]]
SKILL_METHOD = "_sudocode/session/skill"
EngineReview = Callable[[str, str, tuple[str, ...], bytes], Awaitable[str | None]]


async def initialize(
    connection: Connection, engine: Engine, capabilities: dict[str, Any] | None = None
) -> dict[str, Any]:
    info = await connection.send_request(
        "initialize",
        {
            "protocolVersion": 1,
            "clientCapabilities": capabilities or {},
            "clientInfo": {"name": "mosswork", "version": __version__},
        },
    )
    if not supports_session_load(info):
        raise RuntimeError("ACP session recovery is required")
    implementation = info.get("agentInfo")
    expected = {"sudocode": "scode", "deepagent": "moss-harness"}[engine]
    if not isinstance(implementation, dict) or implementation.get("name") != expected:
        raise RuntimeError("Unexpected ACP engine")
    return info


class AcpChat:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._session_id: str | None = None
        self._frames: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=1024)
        self.stop_reason: str | None = None
        self._memory = False
        self._can_close = False
        self._invalid = False
        self._prompting = False
        self._review: EngineReview | None = None
        self._operations: OperationReview | None = None
        self._host_skill: HostSkill | None = None
        self._host_context: HostContext | None = None
        self._stop: asyncio.Event | None = None
        self._connection = Connection(self._receive, writer, reader, observers=[self._observe])

    async def _receive(self, method: str, params: Any, notification: bool) -> Any:
        if notification:
            return None
        if method in (HOST_CONTEXT_METHOD, SKILL_METHOD):
            resolver = self._host_context
            skill = method == SKILL_METHOD
            name = params.get("name") if skill and isinstance(params, dict) else None
            expected = {"sessionId": self._session_id}
            if skill:
                if not isinstance(name, str) or not name or self._host_skill is None:
                    raise RequestError.invalid_params({"reason": "No matching host skill"})
                expected["name"] = name
            stop = self._stop
            if (
                resolver is None
                or not self._prompting
                or self._invalid
                or stop is None
                or stop.is_set()
                or params != expected
            ):
                raise RequestError.invalid_params({"reason": "No matching active host context"})
            try:
                if skill and self._host_skill is not None and isinstance(name, str):
                    text = await self._host_skill(name)
                else:
                    text = await resolver(self._host_skill is not None)
            except Exception:
                raise RequestError.internal_error({"reason": "Host context unavailable"}) from None
            if stop.is_set() or not self._prompting or self._invalid or not text.strip():
                raise RequestError.internal_error({"reason": "Host context withdrawn"})
            return {"content" if skill else "appendSystemPrompt": text}
        if method == "session/request_permission":
            return await self._permission(params)
        raise RequestError.method_not_found(method)

    async def _permission(self, params: Any) -> dict[str, Any]:
        denied = {"outcome": {"outcome": "cancelled"}}
        review = self._review
        if (
            not self._prompting
            or self._invalid
            or review is None
            or not isinstance(params, dict)
            or params.get("sessionId") != self._session_id
        ):
            return denied
        tool, options = params.get("toolCall"), params.get("options")
        if not isinstance(tool, dict) or not isinstance(options, list):
            return denied
        # Keep the ACP option IDs on the server. The dashboard chooses a kind
        # offered by this request and never supplies an engine-specific ID.
        kinds = {"allow_once", "allow_always", "reject_once", "reject_always"}
        choices: dict[str, str] = {}
        for item in options:
            if not isinstance(item, dict):
                return denied
            kind, ident = item.get("kind"), item.get("optionId")
            if (
                not isinstance(kind, str)
                or kind not in kinds
                or kind in choices
                or not isinstance(ident, str)
                or not 0 < len(ident) <= 256
                or ident in choices.values()
                or (ident in kinds and ident != kind)
            ):
                return denied
            choices[kind] = ident
        title, raw = tool.get("title"), tool.get("rawInput")
        if not isinstance(raw, str):
            raw = json.dumps(raw, ensure_ascii=False, sort_keys=True, allow_nan=False)
        if (
            not choices
            or not isinstance(title, str)
            or not 0 < len(title) <= 128
            or not 0 < len(raw) <= 16384
        ):
            return denied
        meta = tool.get("_meta")
        namespace = meta.get("sudocode") if isinstance(meta, dict) else None
        vault = namespace.get("vaultApproval") if isinstance(namespace, dict) else None

        def current() -> bool:
            return (
                self._review is review
                and self._prompting
                and not self._invalid
                and self._stop is not None
                and not self._stop.is_set()
            )

        if vault is not None:
            if (
                not self._operations
                or title != "vault_use"
                or not self._session_id
                or set(choices) != {"allow_once", "reject_once"}
                or not isinstance(vault, dict)
                or vault.get("version") != 1
            ):
                return denied

            async def confirm(details: str) -> bool:
                if not current():
                    return False
                choice = await review(title, details, tuple(choices), b"")
                return current() and choice == "allow_once"

            receipt = await self._operations.review(
                self._session_id, vault.get("challenge"), confirm
            )
            if not receipt or not current():
                return denied
            return {
                "outcome": {"outcome": "selected", "optionId": choices["allow_once"]},
                "_meta": {"sudocode": {"vaultApproval": {"version": 1, "receipt": receipt}}},
            }

        # An ordinary tool confirmation never authorizes a credential use.
        scope = hashlib.sha256(raw.encode()).digest()
        selected = await review(title, raw, tuple(choices), scope)
        if selected is not None and selected in choices and current():
            return {"outcome": {"outcome": "selected", "optionId": choices[selected]}}
        return denied

    def _finish(self) -> None:
        if self._frames.full():
            self._invalid = True
        else:
            self._frames.put_nowait(None)

    def _observe(self, event: StreamEvent) -> None:
        # The SDK dispatches notifications asynchronously. Project in wire order
        # so a final token cannot be overtaken by the prompt response.
        if (
            event.direction != StreamDirection.INCOMING
            or event.message.get("method") != "session/update"
        ):
            return
        # Setup can announce capabilities before session/new returns its ID.
        # session/load can replay history already displayed by the dashboard.
        if not self._prompting or self._invalid:
            return
        params = event.message.get("params")
        if (
            not isinstance(params, dict)
            or not isinstance(params.get("update"), dict)
            or not self._session_id
            or params.get("sessionId") != self._session_id
        ):
            self._invalid = True
            self._finish()
            return
        update = params["update"]
        kind = update.get("sessionUpdate")
        if kind not in ("agent_message_chunk", "agent_thought_chunk"):
            return
        content = update.get("content")
        if (
            not isinstance(content, dict)
            or content.get("type") != "text"
            or not isinstance(content.get("text"), str)
            or self._frames.full()
        ):
            self._invalid = True
            self._finish()
            return
        self._frames.put_nowait(
            {
                "type": "token" if kind == "agent_message_chunk" else "reasoning",
                "node": "agent",
                "content": content["text"],
            }
        )

    async def open(
        self,
        cwd: str,
        session_id: str | None,
        *,
        engine: Engine = "sudocode",
        operations: OperationReview | None = None,
        skill: HostSkill | None = None,
        context: HostContext | None = None,
        require_context: bool = False,
        require_prompt: bool = False,
    ) -> str:
        async with asyncio.timeout(30):
            offer = {"_meta": {"sudocode": {MEMORY_CAPABILITY: {"version": 1}}}}
            if operations:
                offer["_meta"]["sudocode"]["vaultApproval"] = {"version": 1}
            info = await initialize(
                self._connection, engine, offer if engine == "sudocode" else None
            )
            self._memory = engine == "sudocode" and supports_engine_observation(
                info.get("_meta"), MEMORY_CAPABILITY
            )
            if operations and engine != "sudocode":
                raise PermissionError("Unsupported operation client")
            params = {"cwd": cwd, "mcpServers": []}
            if engine == "sudocode" and context and supports_host_context(info):
                params["_meta"] = host_context_meta()
                if supports_engine_observation(info.get("_meta"), "hostSkills"):
                    self._host_skill = skill
                self._host_context = context
            elif require_context:
                raise PermissionError("Engine lacks hostContext v1")
            if session_id is None:
                result = await self._connection.send_request("session/new", params)
                session_id = result.get("sessionId") if isinstance(result, dict) else None
                if not isinstance(session_id, str) or not session_id.strip():
                    raise RuntimeError("Missing ACP session identifier")
            else:
                result = await self._connection.send_request(
                    "session/load",
                    {
                        **params,
                        "sessionId": session_id,
                    },
                )
                if not matches_session(result, session_id):
                    raise RuntimeError("Incorrect ACP session")
            if require_prompt:
                # Only the host that launched this dedicated child may set its policy.
                # Both new and resumed sessions must confirm before accepting input.
                policy = await self._connection.send_request(
                    "session/setPermissionMode",
                    {"sessionId": session_id, "permissionMode": "prompt"},
                )
                if policy != {}:
                    raise RuntimeError("Unconfirmed ACP approval policy")
        if self._invalid:
            raise RuntimeError("Invalid ACP stream")
        self._operations = (
            operations if supports_engine_observation(info.get("_meta"), "vaultApproval") else None
        )
        self._session_id = session_id
        self._can_close = supports_session_close(info)
        return session_id

    async def memory(self, operation: dict[str, str]) -> dict[str, Any]:
        if not self._session_id or self._invalid or self._prompting:
            return {"kind": "unavailable"}
        if not self._memory:
            return {"kind": "unavailable", "reason": "unsupported_capability"}
        async with asyncio.timeout(30):
            response = await self._connection.send_request(
                MEMORY_METHOD, {"sessionId": self._session_id, "operation": operation}
            )
        result = response.get("result") if isinstance(response, dict) else None
        if self._invalid or not isinstance(result, dict):
            raise RuntimeError("Invalid native memory response")
        kind = result.get("kind")
        if kind in ("missing", "unavailable", "conflict", "deleted"):
            return {"kind": kind}
        if kind == "list" and operation["op"] == "list":
            ids = result.get("ids")
            if isinstance(ids, list) and all(isinstance(i, str) for i in ids):
                return {"kind": kind, "ids": ids}
        if (
            kind == "document"
            and operation["op"] in ("read", "replace")
            and result.get("id") == operation["id"]
            and all(isinstance(result.get(k), str) for k in ("revision", "content"))
        ):
            return {k: result[k] for k in ("kind", "id", "content", "revision")}
        raise RuntimeError("Unexpected native memory response")

    async def stream(
        self, text: str, stop: asyncio.Event, review: EngineReview | None = None
    ) -> AsyncGenerator[dict[str, Any], None]:
        if not self._session_id or self._invalid:
            raise RuntimeError("ACP is not connected")
        if stop.is_set():
            return
        session = {"sessionId": self._session_id}

        async def prompt() -> Any:
            reply = asyncio.create_task(
                self._connection.send_request(
                    "session/prompt", text_prompt(session["sessionId"], text)
                )
            )
            cancel = asyncio.create_task(stop.wait())
            try:
                done, _ = await asyncio.wait((reply, cancel), return_when=asyncio.FIRST_COMPLETED)
                if reply in done:
                    return await reply
                async with asyncio.timeout(5):
                    await self._connection.send_notification("session/cancel", session)
                    return await reply
            finally:
                self._prompting = False
                self._finish()
                reply.cancel()
                cancel.cancel()
                await asyncio.gather(reply, cancel, return_exceptions=True)

        self._stop = stop
        self._review = review
        self._prompting = True
        task = asyncio.create_task(prompt())
        try:
            while not self._invalid and (frame := await self._frames.get()) is not None:
                if not stop.is_set():
                    yield frame
            if self._invalid:
                raise RuntimeError("Invalid ACP stream")
            result = await task
            if not isinstance(result, dict) or result.get("stopReason") not in {
                "end_turn",
                "cancelled",
                "max_tokens",
                "max_turn_requests",
            }:
                raise RuntimeError("No confirmed ACP completion")
            self.stop_reason = result["stopReason"]
        finally:
            self._stop = None
            self._review = None
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def close(self, *, detach: Callable[[], Awaitable[None]] | None = None) -> None:
        # Await the engine's writer release while the authenticated transport
        # is still attached. Disconnect alone can race the next session/load.
        session, self._session_id = self._session_id, None
        try:
            async with AsyncExitStack() as cleanup:
                if detach is not None:
                    cleanup.push_async_callback(detach)
                if session and self._can_close and not self._invalid and not self._prompting:
                    async with asyncio.timeout(10):
                        result = await self._connection.send_request(
                            "session/close", {"sessionId": session}
                        )
                    if not matches_session(result, session):
                        raise RuntimeError("Unconfirmed ACP session close")
        finally:
            with suppress(ConnectionError):
                await self._connection.close()
