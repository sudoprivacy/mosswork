"""Employee-facing API. Actor identity always comes from the moss-server login."""

from __future__ import annotations

import os
from typing import Any
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from octop.api.deps import current_user

router = APIRouter(prefix="/api/enterprise-agents", tags=["agents"])


class Turn(BaseModel):
    question: str = Field(min_length=1, max_length=16000)
    key: UUID
    session: UUID | None = None


async def forward(action: str, user: Any, **payload: Any) -> dict[str, Any]:
    url = os.environ["MOSSWORK_ENTERPRISE_URL"].rstrip("/") + "/internal/terminal/" + action
    headers = {"Authorization": "Bearer " + os.environ["MOSSWORK_ENTERPRISE_RUNTIME_SECRET"]}
    try:
        async with httpx.AsyncClient(timeout=180, trust_env=False) as client:
            response = await client.post(url, headers=headers, json={**payload, "user_id": user.id})
    except httpx.RequestError as exc:
        raise HTTPException(503, "Enterprise unavailable") from exc
    if response.is_error:
        raise HTTPException(response.status_code, "Enterprise request failed")
    return dict(response.json())


@router.get("", summary="List enterprise agents published to the employee")
async def catalog(user: Any = Depends(current_user)) -> dict[str, Any]:
    return await forward("catalog", user)


@router.get("/{agent}/history", summary="Read the employee's enterprise conversations")
async def history(agent: int, user: Any = Depends(current_user)) -> dict[str, Any]:
    return await forward("history", user, agent=agent)


@router.post("/{agent}/turn", summary="Run an enterprise agent on the server")
async def turn(agent: int, body: Turn, user: Any = Depends(current_user)) -> dict[str, Any]:
    return await forward(
        "turn", user, agent=agent, **body.model_dump(mode="json", exclude_none=True)
    )
