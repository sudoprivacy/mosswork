"""Identify model errors that require a change before replaying the request."""

from collections.abc import Iterator

from langchain_core.exceptions import (
    ContextOverflowError,
    ModelAuthenticationError,
    ModelInvalidRequestError,
    ModelNotFoundError,
    ModelPermissionDeniedError,
)

from octop.infra.errors import ErrorCode, MossworkError

_NON_RETRYABLE_STATUSES = frozenset({401, 402, 403, 404, 405, 410, 413, 414, 415, 422})
_NON_RETRYABLE_CODES = frozenset(
    {
        "authentication_error",
        "invalid_api_key",
        "invalid_token",
        "permission_error",
        "model_not_found",
        "context_length_exceeded",
        "invalid_parameter",
        "missing_required_parameter",
        "unsupported_parameter",
        "unsupported_value",
        "insufficient_quota",
        "credit_balance_exhausted",
        "api_key_spend_limit_exceeded",
        "project_spend_limit_exceeded",
        "organization_spend_limit_exceeded",
        "organization_usage_limit_exceeded",
        ErrorCode.CREDIT_EXHAUSTED,
        ErrorCode.CREDIT_STREAM_LIMIT,
        ErrorCode.FORBIDDEN,
        ErrorCode.MODEL_NOT_ASSIGNED,
        ErrorCode.MODEL_PRICING_MISSING,
    }
)


def model_error_chain(exc: BaseException) -> Iterator[BaseException]:
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or (
            None if current.__suppress_context__ else current.__context__
        )


def model_error_status(exc: BaseException) -> int | None:
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(getattr(exc, "response", None), "status_code", None)
    return status if isinstance(status, int) else None


def is_non_retryable_model_response(status: int | None, error: dict[str, object]) -> bool:
    if status in _NON_RETRYABLE_STATUSES or any(
        isinstance(value, str) and value in _NON_RETRYABLE_CODES
        for value in (error.get("code"), error.get("type"))
    ):
        return True
    message = error.get("message")
    return (
        status == 400
        and isinstance(message, str)
        and "unsupported tool parameter" in message.lower()
    )


def is_non_retryable_model_error(exc: BaseException) -> bool:
    if isinstance(exc, MossworkError):
        return is_non_retryable_model_response(exc.status, {"code": exc.code})
    if isinstance(
        exc,
        ContextOverflowError
        | ModelAuthenticationError
        | ModelInvalidRequestError
        | ModelNotFoundError
        | ModelPermissionDeniedError,
    ):
        return True
    status = model_error_status(exc)
    return is_non_retryable_model_response(
        status,
        {
            "code": getattr(exc, "code", None),
            "type": getattr(exc, "type", None),
            "message": str(exc) if status == 400 else None,
        },
    )
