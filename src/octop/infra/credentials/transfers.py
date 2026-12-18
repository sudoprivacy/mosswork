"""Bounded, task-specific uploads. No sender-supplied filesystem paths or storage URLs."""

from __future__ import annotations

import asyncio
import base64
import re
import secrets
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, BinaryIO, cast

import httpx
from pydantic import BaseModel, Field

from octop.infra.utils.asyncio import offload
from octop.infra.utils.ssrf_guard import pinned_https_transport


class Chunk(BaseModel):
    id: str = Field(pattern="^[0-9a-f]{32}$")
    size: int = Field(ge=0, le=128 * 1024 * 1024)
    offset: int = Field(ge=0)
    data: str = Field(max_length=43692)
    mime: str = Field(max_length=256, pattern=r"^[ -~]+$")


def _temporary_file() -> BinaryIO:
    return cast(BinaryIO, tempfile.TemporaryFile(mode="w+b"))


class Downloads:
    """One-use continuation handles for bounded files, scoped to the live grant."""

    def __init__(self) -> None:
        self.pending: dict[tuple[Any, ...], tuple[BinaryIO, int, asyncio.TimerHandle]] = {}

    def discard(self, key: tuple[Any, ...]) -> None:
        if entry := self.pending.pop(key, None):
            entry[0].close()
            entry[2].cancel()

    async def start(
        self, scope: tuple[Any, ...], response: httpx.Response, key: str
    ) -> tuple[str, str, int]:
        if len(self.pending) >= 16:
            raise ValueError
        stream = await offload(_temporary_file)
        size = 0
        secret = key.encode()
        tail = b""
        try:
            async for block in response.aiter_bytes(chunk_size=65536):
                size += len(block)
                if size > 128 * 1024 * 1024 or secret in tail + block:
                    raise ValueError
                tail = (tail + block)[-len(secret) :]
                await offload(stream.write, block)
            await offload(stream.seek, 0)
            return await self._read(scope, stream, size)
        except BaseException:
            stream.close()
            raise

    async def resume(self, scope: tuple[Any, ...], handle: str) -> tuple[str, str, int]:
        entry = self.pending.pop((*scope, handle), None)
        if not entry:
            raise ValueError
        stream, remaining, timer = entry
        timer.cancel()
        return await self._read(scope, stream, remaining)

    async def _read(
        self, scope: tuple[Any, ...], stream: BinaryIO, remaining: int
    ) -> tuple[str, str, int]:
        try:
            data = await offload(stream.read, 192 * 1024)
            handle = ""
            if len(data) < remaining:
                handle = secrets.token_hex(16)
                key = (*scope, handle)
                timer = asyncio.get_running_loop().call_later(60, self.discard, key)
                self.pending[key] = (stream, remaining - len(data), timer)
            else:
                stream.close()
            return base64.b64encode(data).decode(), handle, remaining
        except BaseException:
            stream.close()
            raise


class Uploads:
    def __init__(self) -> None:
        self.pending: dict[tuple[Any, ...], tuple[BinaryIO, int, asyncio.TimerHandle]] = {}

    def discard(self, key: tuple[Any, ...]) -> None:
        if item := self.pending.pop(key, None):
            item[0].close()
            item[2].cancel()

    async def append(self, scope: tuple[Any, ...], chunk: Chunk) -> BinaryIO | None:
        key = (*scope, chunk.id, chunk.size, chunk.mime)
        part = base64.b64decode(chunk.data, validate=True)
        end = chunk.offset + len(part)
        if len(part) > 32768 or end > chunk.size or (chunk.size and not part):
            raise ValueError
        if item := self.pending.pop(key, None):
            stream, offset, timer = item
            timer.cancel()
        elif chunk.offset == 0 and len(self.pending) < 16:
            stream = await offload(_temporary_file)
            offset = 0
        else:
            raise ValueError
        try:
            if offset != chunk.offset:
                raise ValueError
            await offload(stream.write, part)
            if end == chunk.size:
                await offload(stream.seek, 0)
                return stream
            timer = asyncio.get_running_loop().call_later(60, self.discard, key)
            self.pending[key] = (stream, end, timer)
            return None
        except BaseException:
            stream.close()
            raise


async def shareone_upload(
    client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
    params: dict[str, str],
    file: BinaryIO,
    size: int,
    check: Callable[[], Awaitable[None]],
) -> httpx.Response:
    filename = params["filename"]
    mime = params["content_type"]
    if not re.fullmatch(r"[\w.+-]+/[\w.+-]+", mime) or set(params) - {
        "filename",
        "content_type",
        "password",
        "watermark",
        "custom_slug",
    }:
        raise ValueError
    fields = {k: v for k, v in params.items() if k not in ("filename", "content_type")}
    attachment = {"file": (filename, file, mime)}
    await check()
    if "Idempotency-Key" not in headers:
        auth = await client.post(
            url + "/credential",
            headers=headers,
            json={k: v for k, v in params.items() if k != "password" and k != "watermark"},
        )
        if auth.is_success:
            ticket = auth.json()
            target = ticket["upload_url"]
            share_id = ticket["share_id"]
            transport = await pinned_https_transport(target)
            async with httpx.AsyncClient(
                transport=transport, trust_env=False, timeout=60
            ) as storage:
                await check()
                if ticket["upload_type"] == "azure":

                    async def chunks() -> AsyncIterator[bytes]:
                        while data := await offload(file.read, 65536):
                            yield data

                    result = await storage.put(
                        target,
                        content=chunks(),
                        headers={
                            "Content-Length": str(size),
                            "Content-Type": mime,
                            "x-ms-blob-type": "BlockBlob",
                        },
                    )
                else:
                    result = await storage.post(
                        target, data=ticket["upload_fields"], files=attachment
                    )
                result.raise_for_status()
            await check()
            return await client.post(
                url + "/confirm", headers=headers, json={**params, "share_id": share_id}
            )
        if auth.status_code != 400 or "Direct upload is only supported" not in auth.text:
            raise ValueError
    await check()
    return await client.post(url, headers=headers, data=fields, files=attachment)
