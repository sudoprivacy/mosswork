"""Transactional handoff of an already-started execution with a sealed pause."""

from __future__ import annotations

import json
from typing import Any

from octop.infra.db.repos.execution import ExecutionConflict, ExecutionRepo, wire

INTENT = "checkpoint.resume.requested"
CLAIM = "checkpoint.resume.claimed"


def _event(conn: Any, run: str, key: str) -> Any:
    row = conn.execute(
        "SELECT payload FROM execution_events WHERE run_id=? AND event_key=?", (run, key)
    ).fetchone()
    return json.loads(row[0]) if row else None


def seal_pause(
    repo: ExecutionRepo, run: str, node: str, boot: str, token: int, seal: dict[str, Any]
) -> None:
    with repo._transaction() as (conn, now):
        row = repo._fence(conn, now, run, node, boot, token)
        if row["state"] != "running" or not _event(
            conn, run, repo._attempt_key(node, boot, token) + ".begun"
        ):
            raise ExecutionConflict("executor_fenced")
        repo._event(
            conn,
            now,
            run,
            "checkpoint.pause." + seal["approval_id"],
            {
                "type": "execution.checkpoint",
                "source": [node, boot, token],
                "seal": seal,
            },
        )


def _eligible(
    repo: ExecutionRepo, conn: Any, now: int, row: Any, key: str, decision: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    run = row["run_id"]
    approval = decision["approval_id"]
    request = json.loads(row["request_json"])
    if (
        row["state"] != "unknown"
        or row["operation"] != "chat"
        or request.get("mode") != "harness"
        or "canonical_actor" in request
    ):
        raise ExecutionConflict("checkpoint_resume_unavailable")
    thread = repo._thread(conn, row["user_id"], row["agent_id"], row["thread_id"])
    if (
        thread["execution_mode"] == "local"
        or not conn.execute(
            "SELECT 1 FROM execution_sessions WHERE thread_id=? AND run_id=?",
            (row["thread_id"], run),
        ).fetchone()
        or conn.execute(
            "SELECT 1 FROM company_runtime_threads WHERE thread_id=?", (row["thread_id"],)
        ).fetchone()
    ):
        raise ExecutionConflict("thread_not_owned")
    sealed = _event(conn, run, "checkpoint.pause." + approval)
    if (
        not sealed
        or sealed["source"] != [row["node_id"], row["incarnation"], row["token"]]
        or not _event(conn, run, "state:awaiting_approval:" + approval)
        or _event(conn, run, CLAIM)
    ):
        raise ExecutionConflict("checkpoint_resume_unavailable")
    seal = sealed["seal"]
    choices = decision["decisions"]
    if (
        len(choices) != 1
        or choices[0].get("type") not in set(seal["allowed"]) & {"respond", "reject", "approve"}
        or (choices[0]["type"] == "respond" and not isinstance(choices[0].get("message"), str))
    ):
        raise ExecutionConflict("approval_not_pending")
    commands = conn.execute("SELECT * FROM execution_commands WHERE run_id=?", (run,)).fetchall()
    if commands and (
        len(commands) != 1
        or tuple(commands[0][field] for field in ("command_key", "kind", "state", "payload"))
        != (key, "approval", "pending", wire(decision))
    ):
        raise ExecutionConflict("command_identity_conflict")
    if row["approval_id"] != approval and not (row["approval_id"] is None and commands):
        raise ExecutionConflict("approval_not_pending")
    if conn.execute(
        "SELECT 1 FROM execution_tools WHERE run_id=? AND state<>'completed' UNION ALL SELECT 1 FROM execution_reservations WHERE run_id=? AND state<>'settled' LIMIT 1",
        (run, run),
    ).fetchone():
        raise ExecutionConflict("checkpoint_effect_unconfirmed")
    binding = conn.execute(
        "SELECT p.*,r.evidence FROM execution_run_placements b JOIN execution_placements p ON "
        "p.instance_id=b.instance_id JOIN agents a ON a.id=p.instance_id AND a.agent_id=p.agent_id "
        "AND a.user_id=p.user_id JOIN execution_workspace_recoveries r ON r.instance_id=b.instance_id "
        "AND r.source_version=b.placement_version AND r.target_node=p.node_id JOIN execution_stops s "
        "ON s.node_id=r.source_node AND s.incarnation=? WHERE b.run_id=? AND p.agent_id=? AND p.user_id=? "
        "AND b.placement_version=? AND p.version=b.placement_version+1 AND p.state='active' AND r.source_node=?",
        (row["incarnation"], run, row["agent_id"], row["user_id"], row["token"], row["node_id"]),
    ).fetchone()
    if not binding:
        raise ExecutionConflict("checkpoint_restore_unconfirmed")
    proof = json.loads(binding["evidence"])["payload"]
    if proof["challenge"]["source_boot"] != row["incarnation"]:
        raise ExecutionConflict("checkpoint_restore_unconfirmed")
    repo._node(conn, now, binding["node_id"], proof["target_boot"], ready=True)
    return seal, {
        "node": binding["node_id"],
        "boot": proof["target_boot"],
        "version": binding["version"],
    }


def request_resume(
    repo: ExecutionRepo, run: str, user: int, key: str, decision: dict[str, Any]
) -> None:
    with repo._transaction() as (conn, now):
        row = conn.execute(
            "SELECT * FROM execution_runs WHERE run_id=? AND user_id=?", (run, user)
        ).fetchone()
        if not row:
            raise ExecutionConflict("execution_not_found")
        previous = _event(conn, run, INTENT)
        if previous:
            if (previous["key"], previous["decision"]) != (key, decision):
                raise ExecutionConflict("command_identity_conflict")
            return
        _, target = _eligible(repo, conn, now, row, key, decision)
        conn.execute(
            "INSERT INTO execution_commands VALUES(?,?,'approval',?,'pending',?) ON CONFLICT(run_id,command_key) DO NOTHING",
            (run, key, wire(decision), now),
        )
        repo._event(
            conn,
            now,
            run,
            INTENT,
            {
                "type": "execution.checkpoint_requested",
                "key": key,
                "decision": decision,
                "target": target,
            },
        )


def claim_resume(repo: ExecutionRepo, node: str, boot: str) -> dict[str, Any] | None:
    with repo._transaction(notify=False) as (conn, now):
        if repo._node(conn, now, node, boot, ready=True)["role"] != "worker":
            raise ExecutionConflict("executor_role_invalid")
        rows = conn.execute(
            "SELECT r.*,e.payload FROM execution_runs r JOIN execution_events e ON e.run_id=r.run_id "
            "AND e.event_key=? JOIN execution_placements p ON p.agent_id=r.agent_id WHERE r.state='unknown' "
            "AND p.node_id=? AND NOT EXISTS (SELECT 1 FROM execution_events c WHERE c.run_id=r.run_id AND c.event_key=?) ORDER BY e.created_at,r.run_id",
            (INTENT, node, CLAIM),
        ).fetchall()
        for row in rows:
            intent = json.loads(row["payload"])
            try:
                seal, target = _eligible(repo, conn, now, row, intent["key"], intent["decision"])
            except ExecutionConflict:
                continue
            if target != intent["target"] or (node, boot) != (target["node"], target["boot"]):
                continue
            if (
                conn.execute(
                    "SELECT 1 FROM execution_node_capacity c WHERE c.node_id=? AND c.running_slots>(SELECT COUNT(*) FROM execution_runs r WHERE r.node_id=c.node_id AND r.run_id<>? AND r.operation<>'desktop' AND r.state IN ('running','awaiting_approval','cancel_requested','unknown'))",
                    (node, row["run_id"]),
                ).fetchone()
                is None
            ):
                return None
            run = row["run_id"]
            conn.execute(
                "UPDATE execution_run_placements SET placement_version=? WHERE run_id=?",
                (target["version"], run),
            )
            conn.execute(
                "UPDATE execution_runs SET state='running',node_id=?,incarnation=?,token=?,approval_id=NULL,updated_at=? WHERE run_id=?",
                (node, boot, target["version"], now, run),
            )
            conn.execute(
                "UPDATE execution_commands SET state='applied' WHERE run_id=? AND command_key=?",
                (run, intent["key"]),
            )
            repo._event(
                conn,
                now,
                run,
                CLAIM,
                {
                    "type": "execution.checkpoint_claimed",
                    "request_id": intent["key"],
                    "operation_id": seal["operation_id"],
                    "target": target,
                },
            )
            return {
                **dict(repo._fence(conn, now, run, node, boot, target["version"])),
                "checkpoint_resume": seal,
                "checkpoint_decision": intent["decision"],
            }
    return None
