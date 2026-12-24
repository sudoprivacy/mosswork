"""Lightweight web edge: local management reads and bounded runtime forwarding.

Runtime routes retain their original authentication at the worker. No caller
identity headers or implicit retries are introduced by this transport.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from contextlib import suppress
from typing import Any
from urllib.parse import urlsplit

import httpx
from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.background import BackgroundTask

from octop.api.common.execution import execution_error_response
from octop.api.common.runtime_routing import (
    creates_agent,
    grant_agent,
    private_copy_source,
    runtime_agent,
    runtime_owner,
)
from octop.api.control import management_path
from octop.api.deps import extract_raw_token, is_desktop_update_path, resolve_user_from_token
from octop.api.middleware.jwt_auth import install as install_jwt_auth
from octop.api.routers import communication, executions, users
from octop.api.routers.auth import client_download_router
from octop.branding import SERVER_NAME
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.execution.enrollment import dynamic_workers
from octop.infra.execution.runtime_grants import GRANT_HEADER
from octop.infra.execution.service import ExecutionConflict

_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)
_LOCAL_USERS = re.compile(r"^/api/users(?:/(?:page|permissions|[0-9]+))?$")


def _origin(upstream: str, setting: str) -> str:
    parsed = urlsplit(upstream)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.query
        or parsed.fragment
        or parsed.path not in {"", "/"}
    ):
        raise ValueError(f"{setting} must be a fixed HTTP(S) origin")
    return upstream.rstrip("/")


def build_web_app(
    server: Any,
    upstream: str,
    *,
    runtime_client: httpx.AsyncClient | None = None,
    control_url: str | None = None,
) -> FastAPI:
    from octop.api.routers.agent_eval import PREFIX as AGENT_EVAL_PREFIX
    from octop.api.routers.agent_eval import install as install_agent_evaluation

    origin = "" if dynamic_workers() and control_url else _origin(upstream, "MOSSWORK_WORKER_URL")
    control = _origin(control_url, "MOSSWORK_CONTROL_URL") if control_url is not None else None
    client = runtime_client or httpx.AsyncClient(
        timeout=httpx.Timeout(120, connect=3, pool=2),
        # Streaming model calls hold a connection until completion. A fixed
        # transport pool must not override the operator's model concurrency.
        limits=httpx.Limits(max_connections=None, max_keepalive_connections=16),
        follow_redirects=False,
        trust_env=False,
    )
    app = FastAPI(title=f"{SERVER_NAME} Web", docs_url=None, openapi_url=None)
    app.state.mosswork_server = server
    app.state.runtime_client = client
    app.add_exception_handler(ExecutionConflict, execution_error_response)
    app.include_router(users.router, prefix="/api/users")
    app.include_router(executions.router, prefix="/api/executions")
    app.include_router(communication.router, prefix="/api/im")
    app.include_router(client_download_router, prefix="/api/auth")
    install_agent_evaluation(app, server.services.paths.root)
    local_updates = server.services.config.desktop_update_source == "local"
    if local_updates:
        from octop.api.routers.update import desktop_router

        app.include_router(desktop_router, prefix="/api/update")

    async def route(
        path: str,
        method: str,
        user: Any,
        query: Any,
        headers: Any,
        raw: str | None,
        *,
        backfill: bool = False,
        team_body: bytes | None = None,
    ) -> tuple[str, str | None]:
        from octop.api.routers.resource_monitoring import resource_monitoring_read

        if resource_monitoring_read(path, method):
            return control or origin, None
        if (
            control
            and method in {"POST", "PATCH", "DELETE", "PUT"}
            and path.startswith("/api/plugins/")
            and not path.startswith("/api/plugins/agents/")
            and user
        ):
            from octop.infra.agents.plugins.delivery import managed_site
            from octop.infra.users.permissions import user_has_permission

            if user_has_permission(user, "plugins") and await server.management_io.run(
                managed_site, server.services
            ):
                raise MossworkError.localized(ErrorCode.PLUGIN_NODE_MANAGED)
        if control and (
            management_path(path, method)
            or (
                not backfill
                and method == "GET"
                and re.fullmatch(r"/api/agents/[^/]+/threads/[^/]+/history/?", path)
            )
        ):
            return control, None
        agent = grant_agent(method, path, query) if control else None
        if control is not None and agent:
            if user is None or not raw:
                raise MossworkError(ErrorCode.AUTH_FAILED, "missing credentials")
            try:
                response = await client.post(
                    control + "/_cluster/runtime-grant",
                    headers={"Authorization": "Bearer " + raw},
                    json={"agent_id": agent, "path": path, "method": method},
                    follow_redirects=False,
                )
                if response.status_code in {401, 403, 404}:
                    raise MossworkError(
                        ErrorCode.FORBIDDEN, "runtime grant denied", status=response.status_code
                    )
                response.raise_for_status()
                data = response.json()
                target = _origin(data["origin"], "runtime grant")
                token = data["token"]
                if (
                    not isinstance(token, str)
                    or not token
                    or not token.isascii()
                    or not token.isprintable()
                ):
                    raise ValueError("invalid runtime grant")
            except (httpx.HTTPError, KeyError, ValueError, TypeError, AttributeError) as exc:
                raise ExecutionConflict("executor_fenced") from exc
            return target, token
        if control and creates_agent(method, path):
            if user is None:
                raise MossworkError(ErrorCode.AUTH_FAILED, "missing credentials")
            from octop.infra.users.expert_access import ExpertAccess
            from octop.infra.users.permissions import user_has_permission

            if not user_has_permission(user, "experts"):
                raise MossworkError(
                    ErrorCode.FORBIDDEN, "permission required", details={"permission": "experts"}
                )
            await server.management_io.run(ExpertAccess(server.services).assert_create, user.id)
            if team_body is not None:
                from pydantic import ValidationError

                from octop.api.routers.teams import TeamCreateBody
                from octop.infra.agents.teams.service import TeamService

                try:
                    team = TeamCreateBody.model_validate_json(team_body)
                except ValidationError as exc:
                    raise MossworkError(
                        ErrorCode.SLASH_BAD_ARGS, "invalid team", status=422
                    ) from exc
                return await server.management_io.run(
                    TeamService(server.services.repos).member_origin, user, team.member_ids
                ), None
            return await server.management_io.run(
                server.services.execution_repo.route_creation, user.id
            ), None
        refresh = re.fullmatch(r"/api/experts/published/([^/]+)/refresh/?", path)
        if control and method == "POST" and refresh and user:
            from octop.infra.agents.experts.publish import assert_can_mutate_published
            from octop.infra.agents.experts.published_creation import require_published_expert

            def refresh_origin(expert_id: str) -> str:
                row = require_published_expert(server.services, expert_id)
                assert_can_mutate_published(row, user)
                source = (
                    server.services.agent_repo.get(row.source_agent_id)
                    if row.source_agent_id
                    else None
                )
                if not source:
                    raise MossworkError.localized(ErrorCode.AGENT_NOT_FOUND)
                target = server.services.execution_repo.route_agent(source.user_id, source.agent_id)
                if not target:
                    raise ExecutionConflict("workspace_placement_unavailable")
                return str(target)

            return await server.management_io.run(refresh_origin, refresh.group(1)), None
        if control and method == "POST" and path.rstrip("/").endswith("/private-instance") and user:
            source = runtime_agent(path, query)
            if source:
                owner = await server.management_io.run(
                    private_copy_source, server.services, user.id, source
                )
                if owner is not None:
                    target = await server.management_io.run(
                        server.services.execution_repo.route_agent, owner, source
                    )
                    if target is None:
                        raise ExecutionConflict("workspace_placement_unavailable")
                    return target, None
        owner = await runtime_owner(server, path, user, query, headers=headers)
        selected = (
            await server.management_io.run(server.services.execution_repo.route, owner) or origin
        )
        if not selected:
            raise ExecutionConflict("executor_fenced")
        return selected, None

    @app.exception_handler(MossworkError)
    async def mosswork_error(_: Request, exc: MossworkError) -> JSONResponse:
        return JSONResponse(status_code=exc.status, content=exc.to_envelope())

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        return {"ok": True, "role": "web", "started_at": server._started_at}

    @app.get("/api/health/ready")
    async def ready() -> JSONResponse:
        try:
            ok = (
                server._started
                and server.execution._accepting
                and await server.management_io.run(
                    server.execution.repo.node_ready,
                    server.execution.node,
                    server.execution.incarnation,
                )
            )
            if ok and control:
                probe = await client.get(control + "/api/health/ready", timeout=3)
                ok = probe.status_code == 200 and probe.json() == {"ok": True, "role": "control"}
            elif ok:
                ok = await server.management_io.run(server.execution.repo.runtime_ready)
        except Exception:
            ok = False
        return JSONResponse(
            status_code=200 if ok else 503, content={"ok": ok, "checks": {"web": ok}}
        )

    @app.middleware("http")
    async def dispatch(request: Request, call_next: Any) -> Any:
        path = request.url.path
        if path == "/_cluster" or path.startswith("/_cluster/"):
            return JSONResponse(status_code=404, content={"detail": "Not Found"})
        local = (
            path in {"/api/health", "/api/health/ready"}
            or path.startswith(AGENT_EVAL_PREFIX + "/")
            or (
                request.method == "GET"
                and (
                    path == "/api/auth/client-downloads"
                    or path.startswith("/api/auth/client-downloads/")
                    or (local_updates and is_desktop_update_path(path))
                )
            )
            or (
                request.method == "POST"
                and path
                in {"/api/auth/client-downloads/challenge", "/api/auth/client-downloads/verify"}
            )
            or path.startswith("/api/im/")
            or (not control and path.startswith("/api/executions/"))
            or (not control and request.method == "GET" and _LOCAL_USERS.fullmatch(path))
            or (control and not path.startswith(("/api/", "/ws/")))
        )
        if local:
            return await call_next(request)
        headers = _headers(request.headers.raw)
        length = request.headers.get("content-length")
        maximum = server.config.max_upload_bytes
        if length is not None and (not length.isdigit() or int(length) > maximum):
            return JSONResponse(status_code=413, content={"detail": "request_too_large"})

        async def content() -> Any:
            size = 0
            async for chunk in request.stream():
                size += len(chunk)
                if size > maximum:
                    raise ValueError("request_too_large")
                yield chunk

        user = getattr(request.state, "mosswork_user", None)
        raw = extract_raw_token(
            authorization=request.headers.get("authorization"),
            access_token=request.query_params.get("access_token"),
        )
        team_body = None
        if control and request.method == "POST" and path.rstrip("/") == "/api/teams":
            try:
                team_body = b"".join([chunk async for chunk in content()])
            except ValueError:
                return JSONResponse(status_code=413, content={"detail": "request_too_large"})
        try:
            selected, grant = await route(
                path,
                request.method,
                user,
                request.query_params,
                request.headers,
                raw,
                team_body=team_body,
            )
        except ExecutionConflict as exc:
            return await execution_error_response(request, exc)
        except MossworkError as exc:
            return JSONResponse(status_code=exc.status, content=exc.to_envelope())
        url = selected + request.scope.get("raw_path", request.url.path.encode()).decode("ascii")
        if grant:
            headers.append((GRANT_HEADER.lower().encode(), grant.encode("ascii")))
        if request.url.query:
            url += "?" + request.url.query
        try:
            response = await client.send(
                client.build_request(
                    request.method,
                    url,
                    headers=headers,
                    content=team_body if team_body is not None else content(),
                ),
                stream=True,
            )
        except (httpx.HTTPError, ValueError):
            return JSONResponse(
                status_code=503,
                content={"detail": "runtime_temporarily_unavailable"},
                headers={"Retry-After": "1"},
            )
        if (
            selected == control
            and response.status_code == 200
            and response.headers.get("X-Mosswork-History-Backfill") == "worker"
        ):
            try:
                target, ticket = await route(
                    path,
                    request.method,
                    user,
                    request.query_params,
                    request.headers,
                    raw,
                    backfill=True,
                )
                if ticket:
                    live = await client.send(
                        client.build_request(
                            "GET",
                            target + url[len(selected) :],
                            headers=[*headers, (GRANT_HEADER.encode(), ticket.encode())],
                        ),
                        stream=True,
                    )
                    if live.is_success:
                        await response.aclose()
                        response = live
                    else:
                        await live.aclose()
            except (ExecutionConflict, MossworkError, httpx.HTTPError):
                pass
        # Stream raw bytes: preserve encoding headers and bound buffering to a chunk.
        result = StreamingResponse(
            response.aiter_raw(),
            status_code=response.status_code,
            background=BackgroundTask(response.aclose),
        )
        result.raw_headers = _headers(response.headers.raw)
        return result

    install_jwt_auth(app, server)

    @app.websocket("/{path:path}")
    async def relay(websocket: WebSocket, path: str) -> None:
        from websockets.asyncio.client import connect
        from websockets.exceptions import ConnectionClosed, InvalidHandshake

        first_frame = None
        accepted = False
        grant = None
        if path == "_cluster" or path.startswith("_cluster/"):
            await websocket.close(code=1008)
            return
        try:
            if path == "api/devices/ws":
                if websocket.headers.get("origin"):
                    await websocket.close(code=4403)
                    return
                await websocket.accept()
                accepted = True
                first_frame = await asyncio.wait_for(websocket.receive_text(), 10)
                if len(first_frame.encode()) > 16384:
                    raise ValueError("device_frame_too_large")
                from octop.infra.devices.protocol import Hello

                hello = Hello.model_validate(json.loads(first_frame))
                digest = hashlib.sha256(hello.credential.encode()).hexdigest()
                devices = server.services.device_repo
                if hello.type == "recover":
                    owner = await server.management_io.run(
                        devices.renewal_owner, digest, int(time.time())
                    )
                elif hello.type == "pair":
                    owner = await server.management_io.run(
                        devices.pairing_owner, digest, int(time.time())
                    )
                else:
                    identity = await server.management_io.run(
                        devices.authenticate, digest, int(time.time())
                    )
                    owner = identity["owner_user_id"] if identity else None
                if owner is None:
                    raise ValueError("device_denied")
                selected = (
                    await server.management_io.run(server.services.execution_repo.route, owner)
                    or origin
                )
                if not selected:
                    raise ExecutionConflict("executor_fenced")
            else:
                raw = websocket.query_params.get("token") or extract_raw_token(
                    authorization=websocket.headers.get("authorization"),
                    access_token=websocket.query_params.get("access_token"),
                )
                user = (
                    await server.management_io.run(resolve_user_from_token, server, raw)
                    if raw
                    else None
                )
                chat = re.fullmatch(r"api/agents/([A-Za-z0-9_-]+)/chat/ws", path)
                if (
                    control
                    and chat
                    and raw
                    and user
                    and grant_agent("WEBSOCKET", "/" + path, websocket.query_params)
                ):
                    from octop.api.routers.chat.durable_edge import control_chat

                    first_frame = await control_chat(websocket, client, control, chat[1], raw)
                    if first_frame is None:
                        return
                    accepted = True
                selected, grant = await route(
                    "/" + path, "WEBSOCKET", user, websocket.query_params, websocket.headers, raw
                )
        except ExecutionConflict:
            await websocket.close(code=1013)
            return
        except (MossworkError, ValueError, TimeoutError):
            await websocket.close(code=4001)
            return
        target = (
            selected.replace("https://", "wss://", 1).replace("http://", "ws://", 1) + "/" + path
        )
        if websocket.url.query:
            target += "?" + websocket.url.query
        headers = [
            (key.decode("latin1"), value.decode("latin1"))
            for key, value in _headers(websocket.headers.raw)
            if key.lower()
            not in {
                b"host",
                b"sec-websocket-key",
                b"sec-websocket-version",
                b"sec-websocket-extensions",
                b"sec-websocket-protocol",
            }
        ]
        if grant:
            headers.append((GRANT_HEADER, grant))
        try:
            async with connect(
                target,
                additional_headers=headers,
                subprotocols=websocket.scope.get("subprotocols", []),
                max_size=1024 * 1024,
                max_queue=16,
                open_timeout=5,
                compression=None,
            ) as remote:
                if not accepted:
                    await websocket.accept(subprotocol=remote.subprotocol)
                if first_frame is not None:
                    await remote.send(first_frame)

                async def outward() -> None:
                    async for message in remote:
                        if isinstance(message, str):
                            await asyncio.wait_for(websocket.send_text(message), 5)
                        else:
                            await asyncio.wait_for(websocket.send_bytes(message), 5)

                async def inward() -> None:
                    while True:
                        message = await websocket.receive()
                        if message["type"] == "websocket.disconnect":
                            return
                        value = message.get("text") or message.get("bytes") or ""
                        if len(value) > 1024 * 1024:
                            await websocket.close(code=1009)
                            return
                        await remote.send(value)

                tasks = {asyncio.create_task(outward()), asyncio.create_task(inward())}
                try:
                    done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    for task in pending:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    if remote.close_code is not None:
                        await websocket.close(
                            code=remote.close_code, reason=remote.close_reason or ""
                        )
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
        except InvalidHandshake as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            with suppress(Exception):
                await websocket.close(code=4001 if status in {401, 403} else 1013)
        except (OSError, TimeoutError, ConnectionClosed):
            pass
        finally:
            with suppress(Exception):
                await websocket.close(code=1013)

    if control:
        from octop.api.app import install_dashboard

        install_dashboard(app, server.config)
    return app


def _headers(headers: list[tuple[bytes, bytes]]) -> list[tuple[bytes, bytes]]:
    excluded = set(_HOP)
    excluded.add(GRANT_HEADER.lower())
    for name, value in headers:
        if name.lower() == b"connection":
            excluded.update(x.strip().lower() for x in value.decode("latin1").split(","))
    return [
        (name, value) for name, value in headers if name.decode("latin1").lower() not in excluded
    ]
