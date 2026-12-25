"""Trusted ACP endpoint for existing MossWork dashboard threads. No HTTP server."""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, aclosing, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from acp.connection import Connection
from acp.exceptions import RequestError
from acp.stdio import stdio_streams

from octop import __version__
from octop.infra.agents.host import AgentHost
from octop.infra.agents.request_wire import json_value
from octop.infra.native_host.hosted import EXTENSION, FRAME_LIMIT, restore_prompt
from octop.infra.users.expert_access import ExpertAccess


@dataclass(slots=True)
class _Lease:
    agent: str
    user: int
    nonce: str
    revision: int
    running: bool = False
    cancelled: bool = False


@dataclass(slots=True)
class _Runtime:
    agent_registry: Any
    gateway: Any


class _Host(AgentHost):
    app_runtime: _Runtime


class DashboardAgent:
    def __init__(self, registry: Any, repos: Any):
        self.registry = registry
        self.repos = repos
        self.connection: Connection
        self._initialized = False
        self._leases: dict[str, _Lease] = {}
        self._revisions: dict[str, int] = {}
        self._loading: dict[str, asyncio.Lock] = {}

    def _authorize(self, thread: str, lease: _Lease) -> None:
        row = self.repos.thread_repo.get(thread)
        agent = self.repos.agent_repo.get(lease.agent)
        if (
            row is None
            or row.agent_id != lease.agent
            or row.user_id != lease.user
            or row.channel_type != "dashboard"
            or row.execution_mode != "server"
            or agent is None
            or not agent.enabled
            or agent.last_state != "running"
            or (agent.user_id != lease.user and not agent.is_shared)
            or self.registry.uses_managed_backend_for(lease.agent)
        ):
            raise PermissionError
        ExpertAccess(self.repos).assert_use(lease.user, lease.agent)

    async def __call__(self, method: str, params: Any, notification: bool) -> Any:
        try:
            return await self._dispatch(method, params, notification)
        except (KeyError, TypeError, ValueError, PermissionError):
            raise RequestError.invalid_params() from None
        except RequestError:
            raise
        except Exception as exc:
            from octop.i18n.domains.stream import public_stream_error

            _, code = public_stream_error(exc)
            raise RequestError.internal_error({"stream": code}) from None

    async def _dispatch(self, method: str, params: Any, notification: bool) -> Any:
        if not isinstance(params, dict) or notification != (method == "session/cancel"):
            raise ValueError
        if method == "initialize" and not self._initialized:
            if (
                params["protocolVersion"] != 1
                or params["clientCapabilities"]["_meta"][EXTENSION] != 1
            ):
                raise ValueError
            self._initialized = True
            return {
                "protocolVersion": 1,
                "agentInfo": {"name": "moss-harness", "version": __version__},
                "agentCapabilities": {"loadSession": True, "_meta": {EXTENSION: 1}},
            }
        if not self._initialized:
            raise PermissionError
        thread, meta = params["sessionId"], params["_meta"][EXTENSION]
        existing = self._leases.get(thread)
        if method == "session/load":
            if not thread or existing or params["cwd"] != "/" or params["mcpServers"] != []:
                raise ValueError
            lease = _Lease(meta["agent"], meta["user"], meta["turn"], meta["revision"])
            if type(lease.user) is not int or not lease.nonce:
                raise ValueError
            self._leases[thread] = lease
            try:
                await asyncio.to_thread(self._authorize, thread, lease)
            except BaseException:
                if self._leases.get(thread) is lease:
                    self._leases.pop(thread, None)
                raise
            return {"sessionId": thread}
        if not existing or existing.nonce != meta["turn"]:
            raise PermissionError
        if method == "session/cancel":
            existing.cancelled = True
            if existing.running:
                self.registry.cancel_stream(existing.agent, thread)
            else:
                self._leases.pop(thread, None)
            return None
        if method != "session/prompt" or existing.running:
            raise PermissionError
        existing.running = True
        try:
            await asyncio.to_thread(self._authorize, thread, existing)
            if not existing.cancelled:
                await self._prompt(thread, existing, restore_prompt(params))
            return {"stopReason": "cancelled" if existing.cancelled else "end_turn"}
        finally:
            self._leases.pop(thread, None)

    async def _prompt(self, thread: str, lease: _Lease, request: dict[str, Any]) -> None:
        agent = lease.agent
        if (
            request.get("thread_id") != thread
            or request.get("agent_id") != agent
            or request.get("user") != str(lease.user)
        ):
            raise PermissionError
        async with self._loading.setdefault(agent, asyncio.Lock()):
            revision = self._revisions.get(agent)
            if revision is not None and revision > lease.revision:
                raise PermissionError
            if revision != lease.revision:
                await self.registry.ensure_dashboard_runtime(agent, refresh=revision is not None)
                self._revisions[agent] = lease.revision
        if lease.cancelled:
            return
        if "decisions" in request:
            stream = self.registry.resume_hitl(
                agent, thread, request["decisions"], user_id=lease.user
            )
        else:
            if not request["source"].startswith("dashboard/"):
                raise PermissionError
            names = request.get("mcp_servers")
            if names:
                await self.registry.prepare_chat_mcp(agent, names, connector_user_id=lease.user)
            stream = self.registry.stream(agent, request)
        async with aclosing(stream):
            if lease.cancelled:
                return
            async for frame in stream:
                if lease.cancelled:
                    break
                await self._update(thread, lease.nonce, frame)

    async def _update(self, thread: str, nonce: str, chunk: Any) -> None:
        # The hot path carries small JSON-native text deltas. Serialize richer
        # frames once to convert typed tool results to their public data shape.
        if isinstance(chunk, dict) and chunk.get("type") in ("token", "reasoning"):
            frame = dict(chunk)
        else:
            frame = json.loads(json.dumps(chunk, default=json_value))
        params: dict[str, Any] = {
            "sessionId": thread,
            "_meta": {EXTENSION: {"turn": nonce, "frame": frame}},
        }
        method = "_mosswork/chunk"
        if frame["type"] in ("token", "reasoning") and isinstance(frame.get("content"), str):
            method = "session/update"
            params["update"] = {
                "sessionUpdate": "agent_message_chunk"
                if frame["type"] == "token"
                else "agent_thought_chunk",
                "content": {"type": "text", "text": frame.pop("content")},
            }
        await self.connection.send_notification(method, params)

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connection = Connection(self, writer, reader, listening=False)
        try:
            await self.connection.main_loop()
        finally:
            for thread, lease in self._leases.items():
                if lease.running:
                    self.registry.cancel_stream(lease.agent, thread)
            await self.connection.close()


@asynccontextmanager
async def runtime(home: Path) -> AsyncIterator[DashboardAgent]:
    from octop.config import load_config
    from octop.infra.agents.manager import AgentManager
    from octop.infra.communication.bridge import CommunicationBridge
    from octop.infra.db.factory import open_database
    from octop.infra.db.services import build_shared_services
    from octop.infra.gateway.gateway import Gateway
    from octop.infra.users.employee_resources import EmployeeResources

    server = _Host(home, role="acp")
    config = server.config = load_config(server.paths.config)
    async with AsyncExitStack() as stack:
        db = open_database(config, server.paths)
        stack.callback(db.close)
        services = server.services = build_shared_services(db=db, paths=server.paths, config=config)
        server.load_runtime_catalogs()
        registry = AgentManager(
            repos=services.repos,
            paths=server.paths,
            config=config,
            expert_catalog=server.expert_catalog,
            plugin_manager=server.plugin_manager,
        )
        gateway = Gateway(agent_manager=registry, repos=services.repos)
        server.app_runtime = _Runtime(registry, gateway)
        server.communication = CommunicationBridge(services)
        await server.communication.start(background=False)
        stack.push_async_callback(server.communication.stop)
        server.employee_resources = registry.employee_resources = EmployeeResources(server)
        stack.push_async_callback(server.employee_resources.drain)
        await gateway.boot(defer_channels=True)
        stack.push_async_callback(gateway.shutdown)
        server.wire_agent_services(registry, gateway)
        stack.push_async_callback(registry.shutdown)
        await registry.boot(lazy=True)
        yield DashboardAgent(registry, services.repos)


async def main() -> None:
    reader, writer = await stdio_streams(limit=FRAME_LIMIT)
    sys.stdout = sys.stderr
    async with runtime(Path(sys.argv[1])) as agent:
        await agent.serve(reader, writer)


if __name__ == "__main__":
    asyncio.run(main())
