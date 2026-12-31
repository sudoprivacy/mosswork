"""Run the bundled page reader in an offline container, brokering only public reads."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import socket
import struct
from typing import Any

from octop.infra.browser.public_http import PageError, PublicPage

_SLOTS = asyncio.Semaphore(2)
_MAX_MESSAGE = 6 * 1024 * 1024


class _Container:
    def __init__(self) -> None:
        self.client: Any = None
        self.container: Any = None
        self.stream: Any = None

    def start(self) -> socket.socket:
        from docker.client import DockerClient
        from docker.types import LogConfig

        image = os.environ.get("MOSSWORK_SANDBOX_IMAGE", "").strip()
        if not image:
            raise PageError("browser_unavailable")
        self.client = DockerClient.from_env(timeout=10)
        self.container = self.client.containers.create(
            image,
            entrypoint=[
                "timeout",
                "-s",
                "KILL",
                "60",
                "python",
                "-IB",
                "-m",
                "moss_browser.isolated_page",
            ],
            command=[],
            network_mode="none",
            user="1000:1000",
            working_dir="/tmp",
            environment={"HOME": "/tmp"},
            read_only=True,
            tmpfs={"/tmp": "rw,nosuid,nodev,size=256m,mode=1777"},
            shm_size="256m",
            cap_drop=["ALL"],
            security_opt=["no-new-privileges:true"],
            mem_limit="1g",
            memswap_limit="1g",
            nano_cpus=1_000_000_000,
            pids_limit=128,
            stdin_open=True,
            auto_remove=True,
            use_config_proxy=False,
            labels={"mosswork.component": "isolated-browser"},
            log_config=LogConfig(type="none"),
        )
        self.stream = self.container.attach_socket(params={"stdin": 1, "stdout": 1, "stream": 1})
        self.container.start()
        sock: socket.socket = getattr(self.stream, "_sock", self.stream)
        return sock

    def close(self) -> None:
        if self.stream is not None:
            with contextlib.suppress(OSError):
                sock = getattr(self.stream, "_sock", self.stream)
                sock.shutdown(socket.SHUT_RDWR)
            with contextlib.suppress(Exception):
                (getattr(self.stream, "_response", None) or self.stream).close()
        if self.container is not None:
            with contextlib.suppress(Exception):  # auto_remove may have won the race
                self.container.remove(force=True)
        if self.client is not None:
            self.client.close()


async def _exchange(sock: socket.socket, page: PublicPage, job: dict[str, Any]) -> dict[str, Any]:
    """Docker attach multiplexes stdout in frames unrelated to NDJSON boundaries."""
    lock = asyncio.Lock()
    pending: set[asyncio.Task[None]] = set()

    async def send(data: dict[str, Any]) -> None:
        async with lock:
            line = json.dumps(data, separators=(",", ":")).encode() + b"\n"
            await asyncio.to_thread(sock.sendall, line)

    async def respond(key: int, request: dict[str, Any]) -> None:
        try:
            reply = await page.resource(request)
        except PageError as exc:
            reply = {"error": exc.code}
        await send({"id": key, **reply})

    await send(job)
    frames = bytearray()
    line = bytearray()
    count = 0
    try:
        while chunk := await asyncio.to_thread(sock.recv, 65536):
            frames.extend(chunk)
            while len(frames) >= 8:
                channel, size = struct.unpack_from(">BxxxI", frames)
                if channel != 1 or size > _MAX_MESSAGE:
                    raise PageError("limit")
                if len(frames) < size + 8:
                    break
                line.extend(frames[8 : size + 8])
                del frames[: size + 8]
                if len(line) > _MAX_MESSAGE:
                    raise PageError("limit")
                while (end := line.find(b"\n")) >= 0:
                    message = json.loads(line[:end])
                    del line[: end + 1]
                    if "result" in message:
                        return dict(message["result"])
                    count += 1
                    if count > 256 or len(pending) >= 16:
                        raise PageError("limit")
                    for done in [task for task in pending if task.done()]:
                        pending.remove(done)
                        done.result()
                    pending.add(
                        asyncio.create_task(respond(int(message["id"]), message["request"]))
                    )
        raise PageError("browser_unavailable")
    finally:
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)


async def render_page(
    page: PublicPage, *, timezone: str, screenshot: bool, target: str, locale: str = "en"
) -> dict[str, Any]:
    job = {
        "url": str(page.url),
        "timezone": timezone,
        "screenshot": screenshot,
        "target": target,
        "locale": locale,
    }
    worker = _Container()
    try:
        async with asyncio.timeout(65), _SLOTS:
            start = asyncio.create_task(asyncio.to_thread(worker.start))
            try:
                # A Docker create already submitted to a thread must be joined before cleanup.
                sock = await asyncio.shield(start)
                result = await _exchange(sock, page, job)
                if error := result.get("error"):
                    raise PageError(str(error))
                return result
            finally:
                if not start.done():
                    await asyncio.gather(start, return_exceptions=True)
                await asyncio.shield(asyncio.to_thread(worker.close))
    except PageError:
        raise
    except Exception:
        raise PageError("browser_unavailable") from None
