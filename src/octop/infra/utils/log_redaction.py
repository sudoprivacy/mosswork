"""Keep query-string credentials out of HTTP and WebSocket request logs."""

from __future__ import annotations

import logging
import re
import traceback
from types import TracebackType

_QUERY_SECRET = re.compile(r"(?i)([?&](?:token|access_token|api_key|ticket)=)[^\s&\"']+")

_DIAGNOSTIC_SECRETS = re.compile(
    r"(?i)(\b(?:authorization|api[_-]?key|access_token|refresh_token|password|"
    r"client_secret|credential|corpsecret|token|secret_blob|vault_ref|basic_auth)"
    r"\b[\"']?\s*[:=]\s*[\"']?)"
    r"(?:Bearer\s+)?[^\s,\"'}&]+"
)
_BEARER = re.compile(r"(?i)\bBearer\s+[^\s,\"']+")
_BASIC_AUTH_HEADER = re.compile(r"(?i)\bBasic\s+[A-Za-z0-9+/=]{8,}")
_SET_COOKIE = re.compile(r"(?i)\bSet-Cookie:\s*[^\r\n]+")
_DEVICE_CREDENTIAL = re.compile(r"mosswork-device\.[A-Za-z0-9._-]+")


def redact_diagnostic(text: str) -> str:
    text = _QUERY_SECRET.sub(r"\1[redacted]", text)
    text = _DIAGNOSTIC_SECRETS.sub(r"\1[redacted]", text)
    text = _BEARER.sub("Bearer [redacted]", text)
    text = _BASIC_AUTH_HEADER.sub("Basic [redacted]", text)
    text = _SET_COOKIE.sub("Set-Cookie: [redacted]", text)
    return _DEVICE_CREDENTIAL.sub("mosswork-device.[redacted]", text)


class DiagnosticFormatter(logging.Formatter):
    def formatException(
        self, ei: tuple[type[BaseException] | None, BaseException | None, TracebackType | None]
    ) -> str:
        exc_type, exc, tb = ei
        if exc_type is None or exc is None:
            return ""
        chain = traceback.TracebackException(exc_type, exc, tb, capture_locals=False)
        pending = [chain]
        while pending:
            current = pending.pop()
            # Diagnostic logs retain contexts hidden by product-facing `from None`.
            current.__suppress_context__ = False
            if current.__cause__ is not None:
                pending.append(current.__cause__)
            if current.__context__ is not None:
                pending.append(current.__context__)
            pending.extend(current.exceptions or [])
        return "".join(chain.format())

    def format(self, record: logging.LogRecord) -> str:
        # Apply to the final text so chained exception messages are covered too.
        cached = record.exc_text
        record.exc_text = None
        try:
            return redact_diagnostic(super().format(record))
        finally:
            record.exc_text = cached


class QuerySecretFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        redacted = _QUERY_SECRET.sub(r"\1[redacted]", message)
        if redacted != message:
            record.msg = redacted
            record.args = ()
        return True


def install_query_secret_filter() -> None:
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access", "httpx"):
        logger = logging.getLogger(name)
        if not any(isinstance(item, QuerySecretFilter) for item in logger.filters):
            logger.addFilter(QuerySecretFilter())
