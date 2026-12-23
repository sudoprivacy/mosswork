"""Pin workspace users until HTTP bodies or interactive shell sessions finish."""

from __future__ import annotations

import uuid
from contextlib import nullcontext
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from octop.api.common.execution import execution_error_response
from octop.api.common.runtime_routing import (
    creates_agent,
    grant_agent,
    private_copy_source,
    runtime_agent,
    runtime_owner,
)
from octop.api.deps import extract_raw_token, resolve_user_from_token
from octop.infra.db.repos.execution import ExecutionConflict
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.execution.runtime_grants import GRANT_HEADER, verify_runtime_grant


class RuntimeActivityMiddleware:
    def __init__(self, app: ASGIApp, *, server: Any) -> None:
        self.app, self.server = app, server

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        shards = getattr(self.server, "runtime_shards", None)
        path = scope.get("path", "")
        if (
            shards is None
            or scope["type"] not in {"http", "websocket"}
            or path.startswith("/api/health")
        ):
            await self.app(scope, receive, send)
            return
        if getattr(shards.service, "lease_lost", False):
            # The last database lease or a signed grant may still look valid
            # after this process has already stopped renewing it.
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1013})
            else:
                response = await execution_error_response(
                    Request(scope, receive), ExecutionConflict("executor_fenced")
                )
                await response(scope, receive, send)
            return
        method = scope.get("method", "WEBSOCKET")
        distributed = getattr(shards.service, "node_channel", None) is not None
        if distributed and scope["type"] == "http":
            from octop.api.control import management_path

            if management_path(path, method):
                await JSONResponse({"detail": "Not Found"}, status_code=404)(scope, receive, send)
                return
        if scope["type"] == "http":
            from octop.api.routers.resource_monitoring import SCRAPE_PATH, resource_monitoring_read

            if path.rstrip("/") == SCRAPE_PATH or resource_monitoring_read(path, method):
                await self.app(scope, receive, send)
                return
        if scope["type"] == "websocket":
            # Chat is pinned by durable runs. Long-lived notification/device
            # sockets alone must not keep every user's runtime resident.
            if not any(
                x in path
                for x in (
                    "terminal/ws",
                    "chat/ws",
                    "browser-stream/ws",
                    "desktop-stream/ws",
                    "mobile-stream/ws",
                    "shell/ws",
                )
            ):
                await self.app(scope, receive, send)
                return
            from starlette.websockets import WebSocket

            socket = WebSocket(scope, receive, send)
            agent_id = runtime_agent(path, socket.query_params)
            raw = socket.query_params.get("token")
            agent = grant_agent(method, path, socket.query_params)
            if not raw and not (distributed and agent):
                await self.app(scope, receive, send)
                return
            try:
                if not raw:
                    raise MossworkError(ErrorCode.AUTH_FAILED, "missing credentials")
                user = await self.server.management_io.run(
                    resolve_user_from_token, self.server, raw
                )
                owner = await runtime_owner(self.server, path, user, socket.query_params)
                if distributed and agent:
                    await verify_runtime_grant(
                        self.server,
                        socket.headers.get(GRANT_HEADER, ""),
                        user=user.id,
                        agent=agent,
                        node=shards.node,
                        incarnation=shards.incarnation,
                        path=path,
                        method=method,
                    )
                elif agent:
                    await self.server.management_io.run(shards.assert_agent, owner, agent)
                else:
                    await self.server.management_io.run(shards.assert_user, owner)
            except MossworkError as exc:
                await socket.close(code=4003 if exc.status == 403 else 4001)
                return
            except ExecutionConflict:
                await socket.close(code=1013)
                return
        else:
            request = Request(scope, receive)
            agent_id = runtime_agent(path, request.query_params)
            user = scope.get("state", {}).get("mosswork_user")
            try:
                owner = await runtime_owner(
                    self.server, path, user, request.query_params, headers=request.headers
                )
                agent = grant_agent(method, path, request.query_params)
                if distributed and agent:
                    raw = extract_raw_token(
                        authorization=request.headers.get("authorization"),
                        access_token=request.query_params.get("access_token"),
                    )
                    if not raw:
                        raise MossworkError(ErrorCode.AUTH_FAILED, "missing credentials")
                    user = await self.server.management_io.run(
                        resolve_user_from_token, self.server, raw
                    )
                    await verify_runtime_grant(
                        self.server,
                        request.headers.get(GRANT_HEADER, ""),
                        user=user.id,
                        agent=agent,
                        node=shards.node,
                        incarnation=shards.incarnation,
                        path=path,
                        method=method,
                    )
                elif agent and user is not None:
                    await self.server.management_io.run(shards.assert_agent, owner, agent)
                elif distributed and creates_agent(method, path):
                    if user is None:
                        raise MossworkError(ErrorCode.AUTH_FAILED, "missing credentials")
                elif (
                    distributed
                    and method == "POST"
                    and path.rstrip("/").endswith("/private-instance")
                    and agent_id
                    and user
                ):
                    source_owner = await self.server.management_io.run(
                        private_copy_source, self.server.services, user.id, agent_id
                    )
                    if source_owner is not None:
                        await self.server.management_io.run(
                            shards.assert_agent, source_owner, agent_id
                        )
                else:
                    await self.server.management_io.run(shards.assert_user, owner)
            except MossworkError as exc:
                await JSONResponse(status_code=exc.status, content=exc.to_envelope())(
                    scope, receive, send
                )
                return
            except ExecutionConflict as exc:
                await (await execution_error_response(request, exc))(scope, receive, send)
                return

        async def forward(message: Message) -> None:
            if (
                message["type"] == "http.response.start"
                and 200 <= message["status"] < 300
                and scope.get("method") not in {"GET", "HEAD", "OPTIONS"}
                and path.startswith("/api/plugins/")
                and not path.startswith("/api/plugins/agents/")
            ):
                # Plugin code/config lives on the shared app volume. Publish a
                # revision only after a successful managed mutation or reload.
                await self.server.management_io.run(
                    self.server.services.settings_repo.set,
                    "execution.plugins_revision",
                    uuid.uuid4().hex,
                )
            await send(message)

        # Private creation pins the actual employee instance in the domain layer;
        # the URL identifies an administrator's source, not that runtime.
        async with (
            nullcontext()
            if path.endswith("/private-instance") or (distributed and path.endswith("/chat/ws"))
            else shards.activity(owner, agent_id)
        ):
            await self.app(scope, receive, forward)
