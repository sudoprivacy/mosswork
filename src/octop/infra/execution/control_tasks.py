"""Employee task admission without loading a workspace in Control."""

from typing import Any

from octop.i18n import lookup
from octop.infra.db.repos.execution import TERMINAL, ExecutionConflict, ExecutionRepo, wire
from octop.infra.db.repos.execution_resume import claim_resume, request_resume, seal_pause
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.utils.error_context import valid_identifier


async def recover_approval(
    server: Any, run: str, user: int, key: str, decision: dict[str, Any]
) -> None:
    repo = server.services.execution_repo
    row = await server.management_io.run(repo.get, run, user=user)
    if not row:
        raise ExecutionConflict("execution_not_found")
    await authorize_instance(server, user, row["agent_id"])
    await server.management_io.run(request_resume, repo, run, user, key, decision)


def worker_claim(
    repo: ExecutionRepo, node: str, boot: str, guarded: bool, recover: bool
) -> dict[str, Any] | None:
    if guarded and recover and (recovered := claim_resume(repo, node, boot)) is not None:
        return recovered
    return repo.claim(node, boot, guarded=guarded)


def record_pause(
    repo: ExecutionRepo, run: str, node: str, boot: str, token: int, seal: dict[str, Any]
) -> None:
    seal_pause(repo, run, node, boot, token, seal)


async def authorize_instance(server: Any, user: int, agent: str) -> int:
    row = await server.management_io.run(server.services.agent_repo.get, agent)
    if row is None or row.user_id != user or not row.enabled:
        raise MossworkError(ErrorCode.NOT_FOUND, "Expert not available")
    await server.employee_resources.authorize(user, agent)
    return int(row.id)


async def submit_text(
    server: Any, user: int, agent: str, thread: str, key: str, text: str
) -> dict[str, Any]:
    await authorize_instance(server, user, agent)
    repo: ExecutionRepo = server.services.execution_repo

    def admit() -> dict[str, Any]:
        turn = {"thread_id": thread, "messages": [{"role": "user", "content": text}]}
        request = {
            "mode": "harness",
            "message_indices": [],
            "request": {**turn, "user": str(user)},
        }
        try:
            return repo.submit(
                user=user, agent=agent, thread=thread, operation="chat", key=key, request=request
            )
        except ExecutionConflict as exc:
            if str(exc) != "execution_identity_conflict":
                raise
            old = repo.by_request(user=user, operation="chat", key=key)
            if not old or (old["agent_id"], old["thread_id"], old["request_json"]) != (
                agent,
                thread,
                wire({**request, "request": turn}),
            ):
                raise
            return old

    run: dict[str, Any] = await server.management_io.run(admit)
    return run


def transition_receipt(
    repo: ExecutionRepo,
    run: str,
    node: str,
    incarnation: str,
    token: int,
    state: str,
    *,
    approval_id: str | None,
    final_frames: list[dict[str, Any]],
    failure: dict[str, Any] | None = None,
) -> dict[str, Any]:
    details = None
    if state == "unknown" and failure:
        details = {"request_id": valid_identifier(failure.get("request_id"))}
        reason = failure.get("reason")
        if isinstance(reason, str) and reason.startswith("stream_errors.") and lookup(reason, "en"):
            details["reason"] = reason
    try:
        repo.transition(
            run,
            node,
            incarnation,
            token,
            state,
            approval_id=approval_id,
            final_frames=final_frames,
            failure=details,
        )
    except ExecutionConflict as exc:
        if (
            str(exc) != "executor_fenced"
            or state not in TERMINAL
            or not repo.node_ready(node, incarnation)
        ):
            raise
        row = repo.get(run)
        if not row or (row["node_id"], row["incarnation"], row["token"], row["state"]) != (
            node,
            incarnation,
            token,
            state,
        ):
            raise
        events = repo.events(run, user=row["user_id"], after=row["event_seq"] - 1, limit=1)
        payload = {
            "type": "execution.state",
            "state": state,
            "approval_id": approval_id,
            "frames": final_frames,
        }
        if (
            not events
            or events[0]["event_key"] != "terminal"
            or wire(events[0]["payload"]) != wire(payload)
        ):
            raise ExecutionConflict("event_identity_conflict") from exc
    return {"ok": True, "run_id": run, "state": state}
