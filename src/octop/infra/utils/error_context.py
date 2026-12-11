"""Correlation from the operation that owns the work."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from octop.infra.utils.execution_context import execution_run_id

request_id: ContextVar[str] = ContextVar("error_request_id", default="")
thread_id: ContextVar[str] = ContextVar("error_thread_id", default="")
task_id: ContextVar[str] = ContextVar("error_task_id", default="")
http_scope: ContextVar[Mapping[str, Any] | None] = ContextVar("error_http_scope", default=None)

_IDENTIFIER = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,199}")


def valid_identifier(value: object) -> str:
    return value if isinstance(value, str) and _IDENTIFIER.fullmatch(value) else ""


def originating_request_id(metadata: Mapping[str, Any]) -> str:
    return (
        valid_identifier(metadata.get("source_request_id"))
        or valid_identifier(metadata.get("request_id"))
        or valid_identifier(metadata.get("client_request_id"))
    )


def execution_request_id(key: object, request_json: str) -> str:
    """Recover the originating UI request for a separately admitted continuation."""
    request = json.loads(request_json)
    if source := valid_identifier(request.get("source_request_id")):
        return source
    # Older dashboard runs stored the UI identifier inside the inbound message.
    message = request.get("message")
    if request.get("mode") == "dashboard" and isinstance(message, dict):
        metadata = message.get("metadata")
        if isinstance(metadata, dict) and (source := originating_request_id(metadata)):
            return source
    return valid_identifier(key)


@contextmanager
def error_scope(
    *, request: object = None, thread: object = None, task: object = None, run: object = None
) -> Iterator[None]:
    tokens = [
        (variable, variable.set(valid_identifier(value)))
        for variable, value in ((request_id, request), (thread_id, thread), (task_id, task))
        if value is not None
    ]
    execution = execution_run_id.set(valid_identifier(run) or None) if run is not None else None
    try:
        yield
    finally:
        if execution is not None:
            execution_run_id.reset(execution)
        for variable, token in reversed(tokens):
            variable.reset(token)


def context_fields() -> dict[str, str]:
    scope = http_scope.get()
    params = scope.get("path_params", {}) if scope is not None else {}
    state = scope.get("state", {}) if scope is not None else {}

    return {
        key: value
        for key, raw in (
            ("request_id", request_id.get()),
            (
                "thread_id",
                params.get("thread_id") or thread_id.get() or state.get("error_thread_id"),
            ),
            ("task_id", params.get("task_id") or task_id.get() or state.get("error_task_id")),
            ("run_id", execution_run_id.get()),
        )
        if (value := valid_identifier(raw))
    }
