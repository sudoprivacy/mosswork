"""Shared request constraints for wallet amounts and accounting dates."""

from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Annotated

from pydantic import AfterValidator, Field


def non_negative_cny(value: str) -> str:
    try:
        amount = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError("Invalid amount") from exc
    if not amount.is_finite() or not 0 <= amount <= Decimal("9223372036854.775807"):
        raise ValueError("Amount outside the supported range")
    return value


def _billing_day(value: str) -> str:
    date.fromisoformat(value)
    return value


def _billing_month(value: str) -> str:
    # Month reports use the first instant of the next month as their upper bound.
    if value == "9999-12":
        raise ValueError("Month outside supported range")
    return value


BillingDay = Annotated[
    str, Field(pattern=r"^[1-9][0-9]{3}-[0-9]{2}-[0-9]{2}$"), AfterValidator(_billing_day)
]
BillingMonth = Annotated[
    str, Field(pattern=r"^[1-9][0-9]{3}-(0[1-9]|1[0-2])$"), AfterValidator(_billing_month)
]
CnyAmount = Annotated[str, AfterValidator(non_negative_cny)]
