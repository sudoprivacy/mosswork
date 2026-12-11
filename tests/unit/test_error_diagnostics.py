from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from octop.api.app import _install_exception_handlers
from octop.api.deps import current_user
from octop.api.middleware.error_context import ErrorContextMiddleware
from octop.api.routers.health import router
from octop.infra.error_diagnostics import (
    ErrorDiagnostics,
    ErrorLogFormatter,
    errors,
    install_error_diagnostics,
)
from octop.infra.utils.error_context import error_scope, request_id
from octop.infra.utils.stream_timeout import StreamTimeout, bounded_stream


def test_suppressed_product_context_is_retained_in_diagnostics():
    handler = ErrorDiagnostics()
    try:
        try:
            raise TimeoutError("database pool blocked")
        except TimeoutError:
            raise RuntimeError("unavailable") from None
    except RuntimeError as exc:
        handler.handle(
            logging.LogRecord(
                "db", logging.ERROR, "", 0, "failed", (), (type(exc), exc, exc.__traceback__)
            )
        )
    assert "database pool blocked" in handler.snapshot()[0]["text"]


def test_original_chain_is_redacted_and_buffer_is_bounded():
    handler = ErrorDiagnostics()
    try:
        try:
            raise ValueError("api_key=secret-sentinel")
        except ValueError as exc:
            raise RuntimeError("model failed") from exc
    except RuntimeError as exc:
        record = logging.LogRecord(
            "provider",
            logging.ERROR,
            __file__,
            0,
            "failed",
            (),
            (type(exc), exc, exc.__traceback__),
        )
        handler.handle(record)
    text = handler.snapshot()[0]["text"]
    assert "ValueError" in text and "RuntimeError" in text
    assert "direct cause" in text
    assert "secret-sentinel" not in text
    for index in range(201):
        handler.handle(logging.LogRecord("provider", logging.ERROR, "", 0, str(index), (), None))
    assert len(handler.snapshot()) == 200
    assert handler.snapshot()[0]["text"] == "200"


@pytest.mark.parametrize("first_chunk", [False, True])
async def test_timeout_retains_blocked_frame_and_closes_stream(first_chunk):
    closed = False

    async def blocked_provider():
        nonlocal closed
        try:
            if first_chunk:
                yield "partial"
            await asyncio.Event().wait()
        finally:
            closed = True

    with pytest.raises(StreamTimeout) as raised:
        async for _ in bounded_stream(blocked_provider(), stage="provider", first=0.01, idle=0.01):
            pass
    assert raised.value.stage == ("provider.idle" if first_chunk else "provider.first_byte")
    assert closed
    handler = ErrorDiagnostics()
    exc = raised.value
    handler.handle(
        logging.LogRecord(
            "provider", logging.ERROR, "", 0, "timeout", (), (type(exc), exc, exc.__traceback__)
        )
    )
    assert "blocked_provider" in handler.snapshot()[0]["text"]
    assert "CancelledError" in handler.snapshot()[0]["text"]


async def test_inner_timeout_keeps_its_stage():
    async def inner():
        raise StreamTimeout("database.pool", 3)
        yield "unreachable"

    with pytest.raises(StreamTimeout) as raised:
        async for _ in bounded_stream(inner(), stage="server", first=1, idle=1):
            pass
    assert raised.value.stage == "database.pool"


async def test_http_failures_are_private_and_lookup_requires_admin():
    app = FastAPI()
    app.add_middleware(ErrorContextMiddleware)
    install_error_diagnostics()
    _install_exception_handlers(app)
    app.include_router(router, prefix="/api/health")
    schema = app.openapi()["paths"]["/api/health/errors"]["get"]
    assert schema["summary"] == "Recent local error stacks"
    assert schema["responses"]["200"]["content"]["application/json"]["schema"]["items"][
        "$ref"
    ].endswith("/ErrorDiagnostic")

    @app.get("/boom/{thread_id}")
    async def boom(thread_id: str):
        try:
            raise ValueError("password=secret-sentinel")
        except ValueError as exc:
            raise HTTPException(502, "upstream unavailable") from exc

    @app.get("/unhandled/{thread_id}")
    async def unhandled(thread_id: str):
        raise RuntimeError("password=secret-sentinel")

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for operation in ("boom", "unhandled"):
            identifier = f"ui-{operation}"
            response = await client.get(
                f"/{operation}/thread-1", headers={"X-mosswork-Request-Id": identifier}
            )
            assert response.status_code >= 500
            assert "secret-sentinel" not in response.text
            assert response.headers["X-mosswork-Request-Id"] == identifier
            assert any(
                item.get("request_id") == identifier and item["thread_id"] == "thread-1"
                for item in errors.snapshot()
            )
        app.dependency_overrides[current_user] = lambda: SimpleNamespace(is_admin=False)
        assert (await client.get("/api/health/errors")).status_code == 403
        app.dependency_overrides[current_user] = lambda: SimpleNamespace(is_admin=True)
        response = await client.get("/api/health/errors")
        assert response.status_code == 200
        assert response.headers["Cache-Control"] == "no-store"
        assert "secret-sentinel" not in response.text
        assert "ValueError" in response.text


@pytest.mark.parametrize("file_first", [True, False])
def test_file_and_live_diagnostics_use_the_same_ids_and_enforce_byte_limit(file_first):
    handler = ErrorDiagnostics()
    formatter = ErrorLogFormatter("%(message)s")
    record = logging.LogRecord("provider", logging.ERROR, "", 0, "中" * 100_000, (), None)
    token = request_id.set("request-id")
    try:
        if file_first:
            disk_record = formatter.format(record)
        handler.handle(record)
        if not file_first:
            disk_record = formatter.format(record)
    finally:
        request_id.reset(token)
    item = handler.snapshot()[0]
    assert f"request_id={item['request_id']}" in disk_record
    assert item["request_id"] == "request-id"
    assert "request_id=request-id" in disk_record
    assert item["truncated"]
    assert len(item["text"].encode("utf-8")) <= 256 * 1024


async def test_error_api_pages_and_filters_repeated_context_ids(monkeypatch):
    handler = ErrorDiagnostics()
    monkeypatch.setattr("octop.api.routers.health.errors", handler)
    app = FastAPI()
    app.include_router(router, prefix="/api/health")
    app.dependency_overrides[current_user] = lambda: SimpleNamespace(is_admin=True)
    for index in range(25):
        record = logging.LogRecord("provider", logging.ERROR, "", 0, f"error {index}", (), None)
        with error_scope(request="group", thread="thread-1", task="task-1"):
            handler.handle(record)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        first = (await client.get("/api/health/errors")).json()
        assert len(first) == 20
        handler.handle(logging.LogRecord("provider", logging.ERROR, "", 0, "new", (), None))
        older = (
            await client.get(
                "/api/health/errors", params={"before": first[-1]["cursor"], "identifier": "group"}
            )
        ).json()
        assert [item["text"] for item in older] == [f"error {i}" for i in range(4, -1, -1)]
        for identifier in ("group", "thread-1", "task-1"):
            filtered = (
                await client.get("/api/health/errors", params={"identifier": identifier})
            ).json()
            assert filtered == first
        latest = (await client.get("/api/health/errors")).json()[0]
        assert latest["text"] == "new"
        assert all(
            latest.get(key) is None for key in ("request_id", "thread_id", "task_id", "run_id")
        )
