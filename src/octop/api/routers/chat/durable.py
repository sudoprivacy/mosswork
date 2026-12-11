"""Control admission and cursor replay for dashboard text turns on existing threads."""

from __future__ import annotations

import json
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, ValidationError, model_validator

from octop.api.common.reads import management_read
from octop.api.deps import current_user, get_server
from octop.api.routers.chat.models import UserTurnWsFrame
from octop.api.routers.chat.turn import (
    PreparedDashboardTurn,
    build_composer_context,
    build_dashboard_inbound,
    content_parts_from_dashboard_turn,
)
from octop.infra.agents.providers.store import ProviderStore
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.execution.control_tasks import authorize_instance
from octop.infra.execution.service import ExecutionConflict, public_frames
from octop.infra.gateway.threads import ThreadRegistry
from octop.infra.users.model_access import ModelAccess

router = APIRouter(prefix="/dashboard")


class DashboardReceipt(BaseModel):
    run_id: str
    receipt: dict[str, Any]


class DashboardText(UserTurnWsFrame):
    model_config = ConfigDict(extra="forbid", strict=True)
    type: Literal["user_turn"] = "user_turn"
    thread_id: str = Field(min_length=1, max_length=128)
    client_request_id: str = Field(
        min_length=1,
        max_length=200,
        validation_alias=AliasChoices("client_request_id", "request_id"),
    )
    text: str = Field(min_length=1, max_length=64000)

    @model_validator(mode="after")
    def plain_turn(self) -> DashboardText:
        if (
            not self.text.strip()
            or self.text.lstrip().startswith("/")
            or self.device
            or self.mcp_servers
            or self.skills
            or self.knowledge_base_ids
            or self.target_agent_ids
            or self.client_pending_id
            or self.expected_turn_id
            or self.delivery not in {None, "auto"}
            or (self.hitl_policy and self.hitl_policy.mode != "ask")
            or (
                self.messages is not None
                and self.messages != [{"role": "user", "content": self.text}]
            )
        ):
            raise ValueError("interactive_turn_requires_worker")
        return self


def is_text_turn(frame: dict[str, Any]) -> bool:
    if frame.get("type") != "user_turn":
        return False
    try:
        DashboardText.model_validate(frame)
    except ValidationError:
        return False
    return True


async def _thread(server: Any, user: Any, agent: str, thread: str) -> Any:
    if getattr(server, "canonical_configuration", None) is not None:
        raise HTTPException(403)
    await authorize_instance(server, user.id, agent)
    row = await management_read(server, server.services.thread_repo.get, thread)
    if row is None or (row.user_id, row.agent_id) != (user.id, agent):
        raise HTTPException(404)
    return row


@router.post("/{agent_id}", status_code=202, summary="Admit an existing dashboard text turn")
async def admit(
    agent_id: str,
    body: DashboardText,
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
) -> DashboardReceipt:
    row = await _thread(server, user, agent_id, body.thread_id)
    turn = body.to_turn_body()
    session = ThreadRegistry.dashboard_key(agent_id=agent_id, user_id=user.id)
    if body.session_key and body.session_key not in {session, row.session_key}:
        raise HTTPException(409, detail="interactive_turn_requires_worker")

    def persist() -> DashboardReceipt:
        services = server.services
        repo = services.execution_repo
        agent = services.agent_repo.get(agent_id)
        if agent is None:
            raise HTTPException(404)
        model = turn.default_model
        if model:
            if not ProviderStore(services.provider_repo).is_model_ref_usable(model):
                raise MossworkError(
                    ErrorCode.SLASH_BAD_ARGS, "default_model must reference an enabled model"
                )
            ModelAccess(services).require(user.id, model)
        elif not user.is_admin:
            ModelAccess(services).resolve(user.id)
        prepared = PreparedDashboardTurn(
            thread_id=body.thread_id,
            session_key=body.session_key or session,
            model_ref=model,
            mcp_servers=body.mcp_servers,
            skills=body.skills,
            inbound_content=content_parts_from_dashboard_turn(turn),
            inbound_attachments=[],
            composer_context=build_composer_context(
                mcp_servers=body.mcp_servers,
                skills=body.skills,
                target_agent_ids=None,
                model_ref=model,
                default_model=agent.default_model,
            ),
        )
        message = build_dashboard_inbound(
            agent_id=agent_id,
            user_id=user.id,
            prepared=prepared,
            turn=turn,
            ws_connection_id="",
            user_is_admin=user.is_admin,
        ).model_dump(mode="json", exclude={"timestamp"})
        message["metadata"].pop("ws_connection_id")
        message["metadata"].pop("client_request_id")
        message["channel_subject"] = {"subject_id": str(user.id)}
        request = {"mode": "dashboard", "message": message}
        updates = {
            field: value
            for field, value in (
                ("model_ref", model),
                ("reasoning_mode", turn.reasoning_mode),
                ("reasoning_effort", turn.reasoning_effort),
            )
            if value is not None and value != getattr(row, field)
        }
        if updates and repo.by_request(user=user.id, operation="chat", key=body.client_request_id):
            updates.clear()
        try:
            run = repo.submit(
                user=user.id,
                agent=agent_id,
                thread=body.thread_id,
                operation="chat",
                key=body.client_request_id,
                request=request,
            )
        except ExecutionConflict as exc:
            if str(exc) == "thread_already_running":
                active = repo.active(body.thread_id)
                if active and active["state"] == "awaiting_approval":
                    raise HTTPException(409, detail="interactive_turn_requires_worker") from exc
            if str(exc) != "execution_identity_conflict":
                raise
            run = repo.by_request(user=user.id, operation="chat", key=body.client_request_id)
            if not run or (run["agent_id"], run["thread_id"]) != (agent_id, body.thread_id):
                raise
            saved = json.loads(run["request_json"])
            if saved.get("mode") == "dashboard":
                saved["message"]["metadata"].pop("_browser_control_epoch", None)
            if saved != request:
                raise
        if updates:
            services.thread_repo.update_composer(body.thread_id, **updates)
        event = repo.events(run["run_id"], user=user.id, limit=1)[0]
        receipt = public_frames(
            event, run=run["run_id"], thread=body.thread_id, locale=user.locale
        )[0]
        return DashboardReceipt(run_id=run["run_id"], receipt=receipt)

    return await management_read(server, persist)


@router.get(
    "/{agent_id}/events", summary="Resume dashboard frames at the original event and frame cursor"
)
async def replay(
    agent_id: str,
    thread_id: str,
    run_id: str | None = None,
    after: int = Query(0, ge=0),
    index: int = Query(-1, ge=-1),
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    await _thread(server, user, agent_id, thread_id)
    repo = server.services.execution_repo

    def page() -> dict[str, Any]:
        run = repo.get(run_id, user=user.id) if run_id else repo.active(thread_id)
        if not run and not run_id:
            return {"run_id": None, "frames": [], "settled": True}
        if not run or (run["user_id"], run["agent_id"], run["thread_id"]) != (
            user.id,
            agent_id,
            thread_id,
        ):
            raise HTTPException(404)
        if after > run["event_seq"]:
            raise HTTPException(422, detail="invalid execution cursor")
        events = repo.events(run["run_id"], user=user.id, after=max(0, after - 1), limit=32)
        frames = [
            frame
            for event in events
            for frame in public_frames(
                event, run=run["run_id"], thread=thread_id, locale=user.locale
            )
            if (frame["event_seq"], frame["event_index"]) > (after, index)
        ]
        last = events[-1]["seq"] if events else after
        settled = last >= run["event_seq"] and (
            run["state"] in {"completed", "cancelled", "failed", "unknown"}
            or (run["state"] == "awaiting_approval" and run["approval_id"] is not None)
        )
        return {"run_id": run["run_id"], "frames": frames, "settled": settled}

    return await management_read(server, page)
