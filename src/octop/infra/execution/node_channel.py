"""Private worker-to-control transport. Endpoint and identity are operator provisioned."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import json
import os
import re
import ssl
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from octop.infra.db.repos.execution import NODE_LEASE_SECONDS, ExecutionConflict


def authenticate_node(node: str, bearer: str, registry: Path) -> bool:
    if not bearer.startswith("Bearer ") or not re.fullmatch(r"[A-Za-z0-9_-]{32,256}", bearer[7:]):
        return False
    digest = hashlib.sha256(bearer[7:].encode("ascii")).hexdigest()
    try:
        records = json.loads(registry.read_bytes())
    except (OSError, ValueError):
        return False
    expected = records.get(node) if isinstance(records, dict) else None
    return (
        isinstance(expected, str) and expected.isascii() and hmac.compare_digest(expected, digest)
    )


class NodeChannel:
    def __init__(self, origin: str, node: str, incarnation: str) -> None:
        parsed = urlsplit(origin)
        host = parsed.hostname or ""
        try:
            loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            loopback = host == "localhost"
        if (
            (parsed.scheme != "https" and not (parsed.scheme == "http" and loopback))
            or not host
            or parsed.username is not None
            or parsed.query
            or parsed.fragment
            or parsed.path not in {"", "/"}
        ):
            raise ValueError("worker control channel requires HTTPS or a loopback tunnel")
        self.node, self.incarnation = node, incarnation
        self.url = origin.rstrip("/") + "/_cluster/worker"
        self.secret = Path(os.environ["MOSSWORK_NODE_TOKEN_FILE"])
        self._lock = asyncio.Lock()
        self._client: httpx.AsyncClient | None = None
        self._renew_before = 0.0

    async def request(self, action: str, **data: Any) -> Any:
        if action not in {"register", "heartbeat"}:
            return await self._send(action, **data)
        clock = asyncio.get_running_loop().time
        duration = NODE_LEASE_SECONDS - 1
        deadline = self._renew_before if action == "heartbeat" else clock() + duration
        async with asyncio.timeout_at(deadline):
            while clock() < deadline:
                started = clock()
                try:
                    result = await self._send(action, **data)
                except httpx.TransportError:
                    if action != "heartbeat":
                        raise
                    await asyncio.sleep(0.5)
                    continue
                if clock() >= min(deadline, started + duration):
                    break
                self._renew_before = started + duration
                return result
        raise ExecutionConflict("executor_fenced")

    async def _send(self, action: str, **data: Any) -> Any:
        async with self._lock:
            if self._client is None:
                context = await asyncio.to_thread(
                    ssl.create_default_context, cafile=os.environ.get("MOSSWORK_CONTROL_CA_FILE")
                )
                self._client = httpx.AsyncClient(verify=context, trust_env=False, timeout=5)
            client = self._client
        token = (await asyncio.to_thread(self.secret.read_text)).strip()
        request = client.build_request(
            "POST",
            self.url + "/" + action,
            headers={"Authorization": "Bearer " + token},
            json={**data, "node": self.node, "incarnation": self.incarnation},
        )
        try:
            response = await client.send(request)
        except httpx.TransportError:
            if action != "event" and not (
                action == "transition" and data.get("state") in {"completed", "failed", "cancelled"}
            ):
                raise
            response = await client.send(request)
        if response.status_code != 200:
            if response.status_code in {409, 413, 429, 503}:
                try:
                    reason = response.json()["error"]["details"]["reason"]
                except (ValueError, KeyError, TypeError):
                    pass
                else:
                    if isinstance(reason, str) and re.fullmatch(r"[a-z_]{1,96}", reason):
                        raise ExecutionConflict(reason)
            raise ExecutionConflict("executor_fenced")
        return response.json()

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
