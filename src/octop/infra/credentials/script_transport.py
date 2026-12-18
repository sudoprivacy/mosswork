"""Run the same bounded loopback HTTP adapter for native and isolated Docker commands."""

from __future__ import annotations

import asyncio
import contextlib
import json
import secrets
import socket
import struct
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from functools import cache
from pathlib import Path
from typing import Any

from octop.infra.credentials.script_services import ScriptService
from octop.infra.utils.asyncio import offload

CallService = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]
MAX_FRAME = 1024 * 1024


@cache
def _listener_source() -> str:
    return Path(__file__).with_name("script_listener.py").read_text(encoding="utf-8")


@asynccontextmanager
async def native_channel() -> AsyncIterator[tuple[Any, Any]]:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-u",
        "-c",
        _listener_source(),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        limit=MAX_FRAME,
    )
    assert process.stdin and process.stdout
    try:
        yield process.stdout, process.stdin
    finally:
        process.stdin.close()
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
        await process.wait()


class _PipeStream:
    """docker-py exposes a Windows named pipe, not an asyncio socket."""

    def __init__(self, pipe: Any) -> None:
        self.pipe = pipe
        self.pending = b""

    async def readexactly(self, size: int) -> bytes:
        data = bytearray(size)
        offset = 0
        while offset < size:
            count = await offload(self.pipe.recv_into, memoryview(data)[offset:])
            if not count:
                raise asyncio.IncompleteReadError(bytes(data[:offset]), size)
            offset += count
        return bytes(data)

    def write(self, data: bytes) -> None:
        self.pending += data

    async def drain(self) -> None:
        while self.pending:
            count = await offload(self.pipe.send, self.pending)
            if not count:
                raise ConnectionError
            self.pending = self.pending[count:]


@asynccontextmanager
async def docker_channel(container: Any) -> AsyncIterator[tuple[Any, Any]]:
    # docker exec has separate stdin and multiplexed stdout/stderr. Never give
    # the skill access to the Docker API or to the controlling stream.
    api = container.client.api
    spec = await offload(
        api.exec_create,
        container.id,
        ["python3", "-I", "-u", "-c", _listener_source()],
        stdin=True,
        stderr=False,
    )
    owned = await offload(api.exec_start, spec["Id"], socket=True)
    try:
        reader: Any
        writer: Any
        pipe = (
            sys.platform == "win32"
            and not isinstance(owned, socket.socket)
            and hasattr(owned, "recv_into")
            and not hasattr(owned, "_sock")
        )
        if pipe:
            reader = writer = _PipeStream(owned)
        else:
            raw = owned if isinstance(owned, socket.socket) else owned._sock
            reader, writer = await asyncio.open_connection(sock=raw.dup(), limit=MAX_FRAME)
        try:

            class DockerOutput:
                buffer = bytearray()

                async def readline(self) -> bytes:
                    while b"\n" not in self.buffer:
                        header = await reader.readexactly(8)
                        stream, size = struct.unpack(">BxxxI", header)
                        if stream != 1 or size > MAX_FRAME - len(self.buffer):
                            raise ValueError("invalid Docker service response")
                        self.buffer.extend(await reader.readexactly(size))
                    line, _, rest = self.buffer.partition(b"\n")
                    self.buffer = rest
                    return bytes(line)

            yield DockerOutput(), writer
        finally:
            if not pipe:
                if writer.can_write_eof():
                    with contextlib.suppress(OSError):
                        writer.write_eof()
                writer.close()
                with contextlib.suppress(OSError):
                    await writer.wait_closed()
    finally:
        response = getattr(owned, "_response", None)
        if response is not None:
            response.close()
        else:
            owned.close()


@asynccontextmanager
async def script_endpoints(
    services: list[ScriptService], call: CallService, *, container: Any = None
) -> AsyncIterator[dict[str, str]]:
    aliases = [service.id for service in services]
    if not aliases:
        yield {}
        return
    if len(aliases) > 16 or len(set(aliases)) != len(aliases):
        raise ValueError("invalid script services")
    handles = {secrets.token_urlsafe(32): alias for alias in aliases}
    channel = docker_channel(container) if container is not None else native_channel()
    async with channel as (reader, writer):

        async def send(message: dict[str, Any]) -> None:
            writer.write((json.dumps(message) + "\n").encode())
            await writer.drain()

        await send(handles)
        hello = json.loads(await asyncio.wait_for(reader.readline(), timeout=10))
        port = hello["port"]
        if type(port) is not int or not 0 < port <= 65535:
            raise ValueError("invalid service listener")
        env = {}
        for handle, service in zip(handles, services, strict=True):
            env[service.id] = f"http://127.0.0.1:{port}/{handle}"
            if service.token_env:
                env[service.token_env] = handle

        async def dispatch() -> None:
            while line := await reader.readline():
                request = json.loads(line)
                if request.get("alias") not in aliases:
                    raise ValueError("unknown script service")
                try:
                    response = await call(request)
                except Exception:
                    response = {
                        "status": 502,
                        "text": "Service request failed",
                        "content_type": "text/plain",
                    }
                await send(response)

        pump = asyncio.create_task(dispatch())
        try:
            yield env
        finally:
            pump.cancel()
            with contextlib.suppress(
                asyncio.CancelledError, ConnectionError, asyncio.IncompleteReadError
            ):
                await pump
