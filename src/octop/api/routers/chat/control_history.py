"""Dashboard history served from the shared Control database."""

from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response

from octop.api.common.reads import management_read
from octop.api.deps import current_user, get_server
from octop.api.routers.chat.serialize import (
    HISTORY_DEFAULT_LIMIT,
    _clamp_history_limit,
    render_projected_rows,
)
from octop.infra.agents.security.hitl_session import parse_hitl_session_policy
from octop.infra.agents.settings.profile import parse_config_json
from octop.infra.agents.threads.artifact import thread_artifacts_payload
from octop.infra.agents.workspace.dir import agent_facing_workspace_dir_from_config
from octop.infra.history.execution_text import history_page
from octop.infra.users.expert_access import ExpertAccess

router = APIRouter()


def _pending_card(repo: Any, active: dict[str, Any] | None) -> dict[str, Any] | None:
    if not active or active["state"] != "awaiting_approval" or not active["approval_id"]:
        return None
    end = active["event_seq"]
    while end > 0:
        start = max(0, end - 16)
        events = repo.events(
            active["run_id"], user=active["user_id"], after=start, limit=end - start
        )
        for event in reversed(events):
            for frame in reversed(event["payload"].get("frames", [])):
                request = frame.get("request") or {}
                if (
                    frame.get("type") == "hitl_required"
                    and (frame.get("pending_id") or request.get("pending_id") or request.get("id"))
                    == active["approval_id"]
                ):
                    return {
                        "pending_id": active["approval_id"],
                        "action_requests": request.get("action_requests", []),
                        "review_configs": request.get("review_configs"),
                    }
        end = start
    return None


@router.get(
    "/agents/{agent_id}/threads/{thread_id}/history",
    summary="Read authorized thread history from Control",
)
async def control_history(
    response: Response,
    agent_id: str,
    thread_id: str,
    limit: int = HISTORY_DEFAULT_LIMIT,
    offset: int = Query(0, le=2**63 - 1024),
    as_user: int | None = None,
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    owner = user.id if as_user is None else as_user
    if (owner != user.id and not user.is_admin) or getattr(
        server, "canonical_configuration", None
    ) is not None:
        raise HTTPException(403)
    response.headers["Cache-Control"] = "private, no-store"
    limit, offset = _clamp_history_limit(limit), max(0, offset)

    def read() -> dict[str, Any]:
        services = server.services
        agent = services.agent_repo.get(agent_id)
        thread = services.thread_repo.get(thread_id)
        if (
            not agent
            or not agent.enabled
            or agent.user_id != owner
            or not thread
            or (thread.agent_id, thread.user_id) != (agent_id, owner)
        ):
            raise HTTPException(404)
        ExpertAccess(services).assert_use(owner, agent_id)
        status = services.thread_message_repo.projection_status(thread_id)
        rows, more = (
            history_page(services, owner, agent_id, thread_id, limit, offset)
            if status == "ready"
            else ([], False)
        )
        active = services.execution_repo.active(thread_id)
        if active and (active["user_id"], active["agent_id"]) != (owner, agent_id):
            raise HTTPException(404)
        workspace = agent_facing_workspace_dir_from_config(parse_config_json(agent.config_json))
        turns = services.company_runtime_repo.artifact_turns(thread_id)
        return {
            **services.company_runtime_repo.thread_state(thread_id),
            **thread_artifacts_payload(
                thread.artifacts,
                Path(workspace) if workspace else server.paths.agent_workspace(agent_id),
                default_agent_id=agent_id,
            ),
            "local_artifact_turns": turns,
            "local_artifacts": list(
                {item["path"]: item for turn in turns for item in turn["files"]}.values()
            ),
            "thread_id": thread_id,
            "messages": render_projected_rows(rows, agent_id, thread_id, user),
            "limit": limit,
            "offset": offset,
            "has_more": more,
            "next_cursor": None,
            "history_status": status,
            "history_loading": status != "ready",
            "history_retry_after_ms": 1500 if status != "ready" else 0,
            "turn_active": bool(
                active and active["state"] in {"queued", "running", "cancel_requested"}
            ),
            "active_execution": {
                "id": active["run_id"],
                "state": active["state"],
                "event_seq": active["event_seq"],
            }
            if active
            else None,
            "hitl_pending": _pending_card(services.execution_repo, active),
            "hitl_policy": parse_hitl_session_policy(thread.hitl_policy).to_dict(),
            "conversation_mode": thread.conversation_mode or "craft",
            "pending_plan_path": thread.pending_plan_path,
        }

    page = await management_read(server, read)
    if page["history_loading"]:
        response.headers["X-Mosswork-History-Backfill"] = "worker"
    return page
