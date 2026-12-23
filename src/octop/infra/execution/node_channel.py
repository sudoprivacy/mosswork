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
from concurrent.futures import ThreadPoolExecutor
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
        private_target = os.environ.get("MOSSWORK_CONTROL_HTTP_IP", "")
        pinned_http = parsed.scheme == "http" and origin.rstrip("/") == os.environ.get(
            "MOSSWORK_TRUSTED_HTTP_ORIGIN"
        )
        if pinned_http:
            address = ipaddress.IPv4Address(private_target)
            if not any(
                address in ipaddress.ip_network(block)
                for block in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
            ):
                raise ValueError("Control HTTP requires an approved private address")
            try:
                literal = ipaddress.ip_address(host)
            except ValueError:
                literal = None
            if literal is not None and literal != address:
                raise ValueError("Control HTTP address differs from configured origin")
        if (
            (
                parsed.scheme != "https"
                and not (parsed.scheme == "http" and (loopback or pinned_http))
            )
            or not host
            or parsed.username is not None
            or parsed.query
            or parsed.fragment
            or parsed.path not in {"", "/"}
        ):
            raise ValueError("worker control channel requires HTTPS or a loopback tunnel")
        self.node, self.incarnation = node, incarnation
        self.url = (
            f"http://{private_target}:{parsed.port or 80}" if pinned_http else origin.rstrip("/")
        ) + "/_cluster/worker"
        self.host_header = {"Host": parsed.netloc} if pinned_http else {}
        self.secret = Path(os.environ["MOSSWORK_NODE_TOKEN_FILE"])
        self._lock = asyncio.Lock()
        self._client: httpx.AsyncClient | None = None
        self._renew_before = 0.0
        # Other async workspace operations can saturate asyncio's default
        # executor. Never queue a lease read behind Docker or a model call.
        self._lease_io = ThreadPoolExecutor(max_workers=1, thread_name_prefix="lease-io")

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
                self._client = httpx.AsyncClient(
                    verify=context, trust_env=False, follow_redirects=False, timeout=5
                )
            client = self._client
        pool = self._lease_io if action in {"register", "heartbeat"} else None
        token = (
            await asyncio.get_running_loop().run_in_executor(pool, self.secret.read_text)
        ).strip()
        request = client.build_request(
            "POST",
            self.url + "/" + action,
            headers={"Authorization": "Bearer " + token, **self.host_header},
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
        self._lease_io.shutdown(wait=False, cancel_futures=True)
        if self._client is not None:
            await self._client.aclose()
