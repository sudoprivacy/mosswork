"""Trusted placements and the exact native conversation for each dashboard thread."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from octop.infra.db.pool import DatabasePool

Engine = Literal["sudocode", "deepagent"]


@dataclass(frozen=True, slots=True)
class AcpPlacement:
    config_home: str
    nexus_binding: str | None = None
    engine: Engine = "sudocode"


@dataclass(frozen=True, slots=True)
class Conversation:
    placement: AcpPlacement
    session_id: str | None
    template_name: str | None = None


_OWNED = """
FROM threads t
JOIN agents a ON a.agent_id = t.agent_id AND a.user_id = t.user_id
JOIN users u ON u.id = a.user_id
JOIN acp_agents l ON l.agent_row_id = a.id
LEFT JOIN acp_sessions s ON s.thread_id = t.thread_id
WHERE a.agent_id = ? AND t.user_id = ?
  AND t.channel_type = 'dashboard' AND t.execution_mode = 'server'
  AND a.kind = 'expert' AND a.enabled = 1 AND a.is_shared = 0 AND u.disabled = 0
"""


class AcpRepo:
    def __init__(self, db: DatabasePool) -> None:
        self._db = db

    def placements(self) -> dict[str, AcpPlacement]:
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT a.agent_id, l.config_home, l.nexus_binding, l.engine FROM acp_agents l JOIN agents a ON a.id = l.agent_row_id"
            ).fetchall()
        return {
            row["agent_id"]: AcpPlacement(row["config_home"], row["nexus_binding"], row["engine"])
            for row in rows
        }

    def owned_acp_sessions(self, agent: str, owner: int) -> list[dict[str, str]]:
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT a.agent_id, a.name, l.engine, t.thread_id, t.title, a.template_name, "
                "CASE WHEN l.nexus_binding IS NULL THEN 'local' ELSE 'nexus' END AS transport "
                + _OWNED
                + " AND s.native_session_id IS NOT NULL AND s.native_session_id <> '' "
                "ORDER BY t.last_active DESC, t.thread_id LIMIT 100",
                (agent, owner),
            ).fetchall()
        return [
            {
                field: row[field] or ""
                for field in (
                    "agent_id",
                    "name",
                    "engine",
                    "thread_id",
                    "title",
                    "template_name",
                    "transport",
                )
            }
            for row in rows
        ]

    def memory_thread(self, agent_id: str, owner: int) -> str | None:
        """Anchor management to a real owned session. Never create a chat on dashboard reads."""
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT t.thread_id "
                + _OWNED
                + " AND s.native_session_id IS NOT NULL AND l.engine = 'sudocode' "
                "ORDER BY t.last_active DESC, t.thread_id LIMIT 1",
                (agent_id, owner),
            ).fetchone()
        return row["thread_id"] if row else None

    def resolve(self, agent_id: str, thread_id: str, owner: int) -> Conversation:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT l.engine, l.config_home, l.nexus_binding, s.native_session_id, a.template_name "
                + _OWNED
                + " AND t.thread_id = ?",
                (agent_id, owner, thread_id),
            ).fetchone()
        if row is None:
            raise PermissionError("ACP conversation unavailable")
        return Conversation(
            AcpPlacement(row["config_home"], row["nexus_binding"], row["engine"]),
            row["native_session_id"],
            row["template_name"],
        )

    def bind(
        self, agent_id: str, thread_id: str, owner: int, session_id: str, *, placement: AcpPlacement
    ) -> None:
        """An engine can receive its first prompt only after this transaction commits."""
        if not session_id.strip():
            raise ValueError("Empty native session")
        with self._db.transaction() as conn:
            result = conn.execute(
                "INSERT INTO acp_sessions(thread_id, native_session_id) "
                "SELECT t.thread_id, ? "
                + _OWNED
                + " AND t.thread_id = ? AND s.thread_id IS NULL AND l.engine = ? AND l.config_home = ? "
                "AND COALESCE(l.nexus_binding, '') = ? "
                "ON CONFLICT (thread_id) DO NOTHING",
                (
                    session_id,
                    agent_id,
                    owner,
                    thread_id,
                    placement.engine,
                    placement.config_home,
                    placement.nexus_binding or "",
                ),
            )
            if result.rowcount != 1:
                raise PermissionError("ACP conversation binding changed")
