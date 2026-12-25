"""Local ACP client for dashboard experts backed by the shared checkpoint store."""

from __future__ import annotations

import asyncio
import sys
import uuid
from asyncio import create_subprocess_exec
from collections.abc import AsyncGenerator
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from acp.connection import Connection, StreamDirection, StreamEvent
from acp.exceptions import RequestError

from octop.infra.agents.request_wire import encode_request
from octop.infra.native_host.acp_protocol import matches_session
from octop.infra.native_host.chat import initialize

EXTENSION = "mosswork.dev/dashboard"
FRAME_LIMIT = 16 * 1024 * 1024


@dataclass(slots=True)
class _Turn:
    agent: str
    nonce: str = field(default_factory=lambda: uuid.uuid4().hex)
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    frames: asyncio.Queue[Any] = field(default_factory=lambda: asyncio.Queue(1024))
    invalid: bool = False

    def put(self, frame: Any) -> None:
        if self.frames.full():
            self.invalid = True
            self.stop.set()
        else:
            self.frames.put_nowait(frame)


def _text_fields(request: dict[str, Any]) -> list[tuple[dict[str, Any], str]]:
    fields: list[tuple[dict[str, Any], str]] = []
    for message in request.get("messages", []):
        record = message.get("data", message)
        content = record.get("content")
        if isinstance(content, str):
            fields.append((record, "content"))
        elif isinstance(content, list):
            fields.extend(
                (block, "text")
                for block in content
                if isinstance(block, dict) and block.get("type") == "text"
            )
    return fields


def restore_prompt(params: dict[str, Any]) -> dict[str, Any]:
    """ACP text is authoritative. The extension retains message structure and attachments."""
    from octop.infra.agents.request_wire import restore_messages

    meta = params["_meta"][EXTENSION]
    request = meta["request"]  # type: dict[str, Any]
    for block, (record, key) in zip(params["prompt"], _text_fields(request), strict=True):
        if block["type"] != "text" or not isinstance(block["text"], str) or record[key] != "":
            raise ValueError("Invalid dashboard text")
        record[key] = block["text"]
    restore_messages(request, meta["messageIndices"])
    return request


def prompt_params(thread: str, request: dict[str, Any], nonce: str) -> dict[str, Any]:
    payload, indices = encode_request(request)
    blocks = []
    for record, key in _text_fields(payload):
        blocks.append({"type": "text", "text": record[key]})
        record[key] = ""
    return {
        "sessionId": thread,
        "prompt": blocks,
        "_meta": {
            EXTENSION: {
                "turn": nonce,
                "request": payload,
                "messageIndices": indices,
            }
        },
    }


class HostedChats:
    """One private pipe per server. No listener or credential in the web protocol."""

    def __init__(self, home: Path):
        self._home = home
        self._lock = asyncio.Lock()
        self._turns: dict[str, _Turn] = {}
        self._revisions: dict[str, int] = {}
        self._process: asyncio.subprocess.Process | None = None
        self._connection: Connection | None = None

    def invalidate(self, agent: str) -> None:
        self._revisions[agent] = self._revisions.get(agent, 0) + 1

    def cancel(self, agent: str, thread: str) -> bool:
        turn = self._turns.get(thread)
        if turn is None or turn.agent != agent:
            return False
        turn.stop.set()
        return True

    def _observe(self, event: StreamEvent) -> None:
        if event.direction != StreamDirection.INCOMING:
            return
        method = event.message.get("method")
        if method not in ("session/update", "_mosswork/chunk"):
            return
        params = event.message.get("params") or {}
        if not isinstance(params, dict) or not isinstance(params.get("sessionId"), str):
            return
        turn = self._turns.get(params["sessionId"])
        if turn is None or turn.stop.is_set():
            return
        metadata = params.get("_meta")
        meta = metadata.get(EXTENSION) if isinstance(metadata, dict) else None
        if not isinstance(meta, dict):
            turn.invalid = True
            turn.stop.set()
            return
        if meta.get("turn") != turn.nonce:
            return
        frame = meta.get("frame")
        if not isinstance(frame, dict) or not isinstance(frame.get("type"), str):
            turn.invalid = True
            turn.stop.set()
            return
        if method == "session/update":
            try:
                frame["content"] = params["update"]["content"]["text"]
            except (TypeError, KeyError):
                turn.invalid = True
                turn.stop.set()
                return
        turn.put(frame)

    async def _receive(self, method: str, params: Any, notification: bool) -> None:
        if not notification:
            raise RequestError.method_not_found(method)

    async def _connect(self) -> Connection:
        async with self._lock:
            if self._connection and self._process and self._process.returncode is None:
                return self._connection
            await self._close()
            process = self._process = await create_subprocess_exec(
                sys.executable,
                "-I",
                "-m",
                "octop.infra.native_host.hosted_worker",
                str(self._home),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                limit=FRAME_LIMIT,
            )
            assert process.stdout and process.stdin
            conn = self._connection = Connection(
                self._receive, process.stdin, process.stdout, observers=[self._observe]
            )
            try:
                async with asyncio.timeout(60):
                    info = await initialize(conn, "deepagent", {"_meta": {EXTENSION: 1}})
                    caps = info["agentCapabilities"]
                    if caps.get("_meta", {}).get(EXTENSION) != 1:
                        raise RuntimeError("Dashboard ACP capability required")
                return conn
            except BaseException:
                await self._close()
                raise

    async def _close(self) -> None:
        conn, self._connection = self._connection, None
        process, self._process = self._process, None
        if conn:
            with suppress(ConnectionError):
                await conn.close()
        if process and process.returncode is None:
            if process.stdin:
                process.stdin.close()
            try:
                await asyncio.wait_for(process.wait(), 15)
            except TimeoutError:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.wait()

    async def close(self) -> None:
        async with self._lock:
            await self._close()

    async def stream(
        self, agent: str, thread: str, user: int, request: dict[str, Any]
    ) -> AsyncGenerator[dict[str, Any], None]:
        if not thread or thread in self._turns or type(user) is not int or user <= 0:
            raise PermissionError("Invalid dashboard turn")
        turn = self._turns[thread] = _Turn(agent)
        try:
            prompt = prompt_params(thread, request, turn.nonce)
            conn = await self._connect()
            scope = {
                "agent": agent,
                "user": user,
                "turn": turn.nonce,
                "revision": self._revisions.get(agent, 0),
            }
            params = {"sessionId": thread, "_meta": {EXTENSION: scope}}
            try:
                async with asyncio.timeout(30):
                    result = await conn.send_request(
                        "session/load", {**params, "cwd": "/", "mcpServers": []}
                    )
                if not matches_session(result, thread):
                    raise PermissionError("Invalid dashboard session")
            except BaseException:
                with suppress(ConnectionError):
                    await conn.send_notification("session/cancel", params)
                raise
            if turn.stop.is_set():
                await conn.send_notification("session/cancel", params)
                return
            reply = asyncio.create_task(conn.send_request("session/prompt", prompt))
            reply.add_done_callback(lambda _: turn.put(None))

            async def cancel() -> None:
                await turn.stop.wait()
                if not reply.done():
                    await conn.send_notification("session/cancel", params)
                    try:
                        await asyncio.wait_for(asyncio.shield(reply), 5)
                    except TimeoutError:
                        reply.cancel()

            watcher = asyncio.create_task(cancel())
            try:
                while not turn.invalid and (frame := await turn.frames.get()) is not None:
                    if not turn.stop.is_set():
                        yield frame
                if turn.invalid:
                    raise RuntimeError("Invalid dashboard ACP stream")
                if not turn.stop.is_set():
                    try:
                        result = await reply
                    except RequestError as error:
                        from octop.i18n.domains.stream import PublicStreamFailure

                        if isinstance(error.data, dict):
                            raise PublicStreamFailure(error.data.get("stream")) from None
                        raise
                    if not isinstance(result, dict) or result.get("stopReason") != "end_turn":
                        raise RuntimeError("No confirmed ACP completion")
            finally:
                if not reply.done():
                    turn.stop.set()
                    await asyncio.gather(watcher, return_exceptions=True)
                watcher.cancel()
                reply.cancel()
                await asyncio.gather(watcher, reply, return_exceptions=True)
        finally:
            self._turns.pop(thread, None)
