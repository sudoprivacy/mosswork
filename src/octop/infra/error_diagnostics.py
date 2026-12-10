"""Local error records; no telemetry, request bodies, headers or frame locals."""

from __future__ import annotations

import logging
from collections import deque
from typing import Any

from octop.infra.utils.error_context import context_fields
from octop.infra.utils.log_redaction import DiagnosticFormatter

_MAX_RECORD_BYTES = 256 * 1024


def _is_failure(record: logging.LogRecord) -> bool:
    return record.levelno >= logging.ERROR or (
        record.levelno >= logging.WARNING and bool(record.exc_info)
    )


def _correlate(record: logging.LogRecord) -> dict[str, str]:
    fields = context_fields()
    fields.update(getattr(record, "error_context", {}))
    record.error_context = fields
    return fields


class ErrorLogFormatter(DiagnosticFormatter):
    """Use the same identifiers in rotating logs and in the live diagnostic list."""

    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        if not _is_failure(record):
            return text
        fields = _correlate(record)
        if not fields:
            return text
        tags = " ".join(f"{key}={value}" for key, value in fields.items())
        first_line, separator, remainder = text.partition("\n")
        return f"{first_line} {tags}{separator}{remainder}"


class ErrorDiagnostics(logging.Handler):
    """Keep recent failures in memory; rotating logs retain the full formatted record."""

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.records: deque[dict[str, Any]] = deque(maxlen=200)
        self.cursor = 0
        self.setFormatter(DiagnosticFormatter("%(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        if not _is_failure(record):
            return
        fields = _correlate(record)
        self.cursor += 1
        encoded = self.format(record).encode("utf-8", errors="replace")
        self.records.append(
            {
                "cursor": self.cursor,
                **fields,
                "timestamp": record.created,
                "logger": record.name,
                "level": record.levelname,
                "text": encoded[-_MAX_RECORD_BYTES:].decode("utf-8", errors="ignore"),
                "truncated": len(encoded) > _MAX_RECORD_BYTES,
            }
        )

    def snapshot(
        self, *, limit: int = 200, before: int | None = None, identifier: str = ""
    ) -> list[dict[str, Any]]:
        self.acquire()
        try:
            rows = list(reversed(self.records))
        finally:
            self.release()
        if before is not None:
            rows = [row for row in rows if row["cursor"] < before]
        if identifier:
            rows = [
                row
                for row in rows
                if any(
                    row.get(key) == identifier
                    for key in ("request_id", "thread_id", "task_id", "run_id")
                )
            ]
        return rows[:limit]


errors = ErrorDiagnostics()


def install_error_diagnostics() -> None:
    root = logging.getLogger()
    if errors not in root.handlers:
        root.addHandler(errors)


def log_exception(logger: logging.Logger, message: str, exc: BaseException) -> None:
    """Keep the original exception chain and the context of the operation that failed."""
    fields = context_fields()
    logger.error(
        "%s",
        message,
        exc_info=(type(exc), exc, exc.__traceback__),
        extra={"error_context": fields},
    )
