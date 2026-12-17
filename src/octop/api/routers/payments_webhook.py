"""Public payment webhooks. JWT is skipped for this prefix."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import PlainTextResponse, Response

from octop.api.deps import get_server
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.payments import MOCK_CHANNELS, mock_enabled
from octop.infra.payments.fuiou import METHODS as FUIOU_METHODS
from octop.infra.payments.webhook import apply_webhook

router = APIRouter()


@router.post("/webhooks/{provider}", summary="Payment provider webhook")
async def payment_webhook(
    provider: str,
    request: Request,
    server: Any = Depends(get_server),
) -> Response:
    if provider in MOCK_CHANNELS and not mock_enabled():
        raise MossworkError(ErrorCode.RECHARGE_STATE_INVALID, "payment method disabled", status=400)
    body = await request.body()
    from octop.infra.utils.asyncio import offload

    result = await offload(
        apply_webhook,
        server.services.db,
        provider,
        dict(request.headers),
        body,
        secret_repo=server.services.secret_repo,
        fuiou_config=server.services.config.fuiou,
    )
    if provider in FUIOU_METHODS:
        if result["result"] == "rejected":
            return PlainTextResponse("fail", status_code=400)
        return PlainTextResponse("success")
    if provider.startswith("alipay"):
        return PlainTextResponse("success" if result["result"] != "rejected" else "fail")
    status = 400 if result["result"] in {"rejected", "mismatch"} else 200
    return Response(status_code=status)
