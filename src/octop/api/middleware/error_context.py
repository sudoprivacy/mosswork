"""Bind the caller's operation context at HTTP ingress."""

from __future__ import annotations

import uuid

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from octop.infra.utils.error_context import error_scope, http_scope, valid_identifier


class ErrorContextMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = dict(scope["headers"])

        def header_id(name: bytes) -> str:
            return valid_identifier(headers.get(name, b"").decode("ascii", errors="replace"))

        identifier = header_id(b"x-mosswork-request-id") or uuid.uuid4().hex
        thread = header_id(b"x-mosswork-thread-id")
        task = header_id(b"x-mosswork-task-id")
        state = scope.setdefault("state", {})
        state.update(error_request_id=identifier, error_thread_id=thread, error_task_id=task)
        route = http_scope.set(scope)

        async def response(message: Message) -> None:
            if message["type"] == "http.response.start":
                message.setdefault("headers", []).append(
                    (b"x-mosswork-request-id", identifier.encode("ascii"))
                )
            await send(message)

        try:
            with error_scope(request=identifier, thread=thread, task=task):
                await self.app(scope, receive, response)
        finally:
            http_scope.reset(route)
