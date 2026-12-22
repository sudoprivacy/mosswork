"""Serve published Enterprise experts through the standard dashboard thread protocol."""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import UUID, uuid4

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    Response,
    WebSocket,
    WebSocketDisconnect,
)
from pydantic import BaseModel, Field, ValidationError

from octop.api.common.reads import management_read
from octop.api.deps import current_user, resolve_user_from_token
from octop.api.enterprise_console.terminal import Turn, forward
from octop.infra.errors import MossworkError

router = APIRouter(prefix="/api/agents/enterprise-{agent:int}", tags=["agents"])


async def published_experts(user: Any) -> list[dict[str, Any]]:
    rows = (await forward("catalog", user))["agents"]
    return [
        {
            "id": -a["id"],
            "agent_id": f"enterprise-{a['id']}",
            "name": a["name"],
            "description": a["description"],
            "default_model": a["model"],
            "state": "running",
            "kind": "expert",
            "managed": True,
            "can_edit": False,
            "requires_private_instance": False,
            "is_shared": True,
            "is_owner": False,
            "config": {},
            "welcome_message": a["description"],
        }
        for a in rows
        if a["can_run"]
    ]


@router.get("", summary="Get a published enterprise expert")
async def expert(agent: int, user: Any = Depends(current_user)) -> dict[str, Any]:
    rows = await published_experts(user)
    row = next((r for r in rows if r["agent_id"] == f"enterprise-{agent}"), None)
    if not row:
        raise HTTPException(404)
    return row


@router.get("/status", summary="Get the enterprise expert's availability")
async def status(agent: int, user: Any = Depends(current_user)) -> dict[str, Any]:
    row = await expert(agent, user)
    return {"state": row["state"], "last_error": None, "channels": [], "cron_jobs": []}


@router.get("/chat/welcome", summary="Show the published enterprise expert introduction")
async def welcome(agent: int, user: Any = Depends(current_user)) -> dict[str, Any]:
    row = await expert(agent, user)
    result: dict[str, Any] = {
        "welcome_message": {"zh": row["description"], "en": row["description"]},
        "quick_prompts": [],
    }
    try:
        result["review_notice"] = await forward("review-notice", user)
    except HTTPException:
        # The notice must never block the chat welcome itself.
        pass
    return result


@router.get("/skills", summary="List employee-selectable skills")
@router.get("/subagents", summary="List employee-selectable subagents")
async def selectable_resources(
    agent: int, user: Any = Depends(current_user)
) -> list[dict[str, Any]]:
    # The published manifest binds these resources on the server.
    await expert(agent, user)
    return []


@router.post("/read", status_code=204, summary="Acknowledge enterprise expert selection")
async def read_expert(agent: int, user: Any = Depends(current_user)) -> Response:
    await expert(agent, user)
    return Response(status_code=204)


@router.get("/threads", summary="List the employee's enterprise conversations")
async def threads(
    agent: int, limit: int = Query(50, ge=1, le=500), user: Any = Depends(current_user)
) -> list[dict[str, Any]]:
    return list((await forward("threads", user, agent=agent, limit=limit))["threads"])


@router.post("/threads", status_code=201, summary="Create an enterprise conversation")
async def create(agent: int, user: Any = Depends(current_user)) -> dict[str, Any]:
    return await forward("new-thread", user, agent=agent)


@router.get("/threads/{thread}/history", summary="Read enterprise conversation messages")
async def history(
    agent: int,
    thread: UUID,
    limit: int = Query(25, ge=1, le=500),
    offset: int = Query(0, ge=0),
    user: Any = Depends(current_user),
) -> dict[str, Any]:
    return await forward(
        "thread-history", user, agent=agent, session=str(thread), limit=limit, offset=offset
    )


class SelectThread(BaseModel):
    thread_id: UUID


@router.patch("/session", summary="Open an existing enterprise conversation")
async def select(
    agent: int, body: SelectThread, user: Any = Depends(current_user)
) -> dict[str, Any]:
    return await forward("thread-state", user, agent=agent, session=str(body.thread_id))


@router.post(
    "/threads/{thread}/read",
    status_code=204,
    summary="Acknowledge enterprise conversation selection",
)
async def read_thread(agent: int, thread: UUID, user: Any = Depends(current_user)) -> Response:
    await forward("thread-state", user, agent=agent, session=str(thread))
    return Response(status_code=204)


class EditThread(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    pinned: bool | None = None


@router.patch("/threads/{thread}", summary="Rename or pin an enterprise conversation")
async def edit(
    agent: int, thread: UUID, body: EditThread, user: Any = Depends(current_user)
) -> dict[str, Any]:
    return await forward(
        "edit-thread", user, agent=agent, session=str(thread), **body.model_dump(exclude_none=True)
    )


@router.delete(
    "/threads/{thread}",
    status_code=204,
    summary="Remove an enterprise conversation from employee history",
)
async def remove(agent: int, thread: UUID, user: Any = Depends(current_user)) -> Response:
    await forward("hide-thread", user, agent=agent, session=str(thread))
    return Response(status_code=204)


@router.websocket("/chat/ws")
async def chat(websocket: WebSocket, agent: int, token: str = "") -> None:
    server = websocket.app.state.mosswork_server
    try:
        await management_read(server, resolve_user_from_token, server, token)
        await websocket.accept()
        while True:
            frame = await websocket.receive_json()
            user = await management_read(server, resolve_user_from_token, server, token)
            try:
                kind = frame.get("type")
                if kind == "ping":
                    await websocket.send_json({"type": "pong"})
                    continue
                thread = str(UUID(frame.get("thread_id") or ""))
                if kind == "subscribe":
                    result = await forward("thread-state", user, agent=agent, session=thread)
                    await websocket.send_json(
                        {
                            "type": "turn_status",
                            "thread_id": thread,
                            "active": result["turn_active"],
                        }
                    )
                    # A returning client can reconnect while a previous socket's turn is still completing.
                    if result["turn_active"]:
                        while result["turn_active"]:
                            await asyncio.sleep(1)
                            user = await management_read(
                                server, resolve_user_from_token, server, token
                            )
                            result = await forward(
                                "thread-state", user, agent=agent, session=thread
                            )
                        await websocket.send_json({"type": "done", "thread_id": thread})
                    continue
                if kind != "user_turn":
                    raise ValueError
                if any(not isinstance(m.get("content"), str) for m in frame.get("messages", [])):
                    raise HTTPException(422, "企业智能体当前支持文本消息。")
                body = Turn(
                    question=frame.get("text"),
                    session=UUID(thread),
                    key=UUID(frame["client_request_id"])
                    if frame.get("client_request_id")
                    else uuid4(),
                )
                result = await forward("turn", user, agent=agent, **body.model_dump(mode="json"))
                user = await management_read(server, resolve_user_from_token, server, token)
                await forward("thread-state", user, agent=agent, session=thread)
                await websocket.send_json(
                    {
                        "type": "token",
                        "thread_id": thread,
                        "content": result["answer"] or result["status_label"],
                    }
                )
                await websocket.send_json({"type": "done", "thread_id": thread})
            except (HTTPException, ValidationError, ValueError, TypeError) as exc:
                message = exc.detail if isinstance(exc, HTTPException) else "无效的企业会话请求。"
                await websocket.send_json({"type": "error", "message": message})
                await websocket.send_json({"type": "done"})
    except WebSocketDisconnect:
        return
    except MossworkError:
        await websocket.close(code=4001)
