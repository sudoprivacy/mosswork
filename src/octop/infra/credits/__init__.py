"""RMB micro-CNY credit wallet for external event vouchers."""

from octop.infra.errors import ErrorCode, MossworkError


def is_credit_admission_error(exc: BaseException) -> bool:
    return isinstance(exc, MossworkError) and exc.code in {
        ErrorCode.CREDIT_EXHAUSTED,
        ErrorCode.MODEL_PRICING_MISSING,
        ErrorCode.CREDIT_STREAM_LIMIT,
    }
