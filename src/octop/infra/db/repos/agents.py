"""Agent table access."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Literal

from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos._base import UNSET, DbRow, bool_int, map_rows, now_ts, optional_updates
from octop.infra.db.repos.acp import AcpPlacement
from octop.infra.db.repos.settings import SettingsRepo
from octop.infra.db.retention import assert_agent_deletable


def _opt_str(r: DbRow, key: str) -> str | None:
    try:
        value = r[key]
    except (KeyError, IndexError):
        return None
    if value is None:
        return None
    text = str(value)
    return text if text else None


@dataclass(frozen=True)
class AgentRow:
    id: int
    agent_id: str
    user_id: int | None
    name: str
    description: str | None
    persona_mbti: str | None
    default_model: str | None
    system_prompt: str | None
    enabled: int
    config_json: str | None
    last_state: str | None
    last_error: str | None
    created_at: int
    updated_at: int
    icon: str | None = None
    template_name: str | None = None
    is_shared: int = 0
    color: str | None = None
    icon_name: str | None = None
    icon_url: str | None = None
    skill_package_ids: str | None = None
    published_expert_id: str | None = None
    welcome_message: str | None = None
    knowledge_base_ids: str | None = None
    mcp_servers: str | None = None
    kind: str = "expert"

    @classmethod
    def from_row(cls, r: DbRow) -> AgentRow:
        try:
            is_shared = int(r["is_shared"])
        except KeyError:
            is_shared = 0
        try:
            kind_raw = r["kind"]
        except (KeyError, IndexError):
            kind_raw = None
        kind = str(kind_raw).strip() if kind_raw else "expert"
        if kind not in {"expert", "team"}:
            kind = "expert"
        return cls(
            id=r["id"],
            agent_id=r["agent_id"],
            user_id=r["user_id"],
            name=r["name"],
            description=r["description"],
            persona_mbti=r["persona_mbti"],
            default_model=r["default_model"],
            system_prompt=r["system_prompt"],
            enabled=r["enabled"],
            config_json=r["config_json"],
            last_state=r["last_state"],
            last_error=r["last_error"],
            created_at=r["created_at"],
            updated_at=r["updated_at"],
            icon=r["icon"],
            template_name=r["template_name"],
            is_shared=is_shared,
            color=_opt_str(r, "color"),
            icon_name=_opt_str(r, "icon_name"),
            icon_url=_opt_str(r, "icon_url"),
            skill_package_ids=_opt_str(r, "skill_package_ids"),
            published_expert_id=_opt_str(r, "published_expert_id"),
            welcome_message=_opt_str(r, "welcome_message"),
            knowledge_base_ids=_opt_str(r, "knowledge_base_ids"),
            mcp_servers=_opt_str(r, "mcp_servers"),
            kind=kind,
        )


class AgentRepo:
    def __init__(self, db: DatabasePool) -> None:
        self._db = db

    def create(
        self,
        *,
        agent_id: str,
        user_id: int | None,
        name: str,
        description: str | None = None,
        persona_mbti: str | None = None,
        default_model: str | None = None,
        system_prompt: str | None = None,
        config_json: str | None = None,
        icon: str | None = None,
        template_name: str | None = None,
        color: str | None = None,
        icon_name: str | None = None,
        icon_url: str | None = None,
        skill_package_ids: str | None = None,
        published_expert_id: str | None = None,
        welcome_message: str | None = None,
        knowledge_base_ids: str | None = None,
        mcp_servers: str | None = None,
        kind: str = "expert",
        creation_executor: tuple[str, str] | None = None,
        execution_backend: Literal["managed"] | None = None,
        acp_placement: AcpPlacement | None = None,
    ) -> str:
        if acp_placement is not None and (
            not acp_placement.config_home or execution_backend != "managed"
        ):
            raise ValueError("ACP requires an explicit managed placement")
        if execution_backend is not None and (
            execution_backend != "managed" or user_id is None or kind != "expert"
        ):
            raise ValueError("Managed execution requires an owned expert")
        if execution_backend is not None and creation_executor is not None:
            raise ValueError("An Agent cannot use two execution placements")
        ts = now_ts()
        agent_kind = kind if kind in {"expert", "team"} else "expert"
        placement = None
        if creation_executor is not None:
            from octop.infra.db.repos.execution import ExecutionRepo

            placement = ExecutionRepo(self._db)
        transaction = placement.placement_transaction() if placement else self._db.transaction()
        with transaction as conn:
            conn.execute(
                "INSERT INTO agents(agent_id, user_id, name, description, "
                "persona_mbti, default_model, system_prompt, enabled, config_json, icon, "
                "template_name, color, icon_name, icon_url, skill_package_ids, "
                "published_expert_id, welcome_message, knowledge_base_ids, mcp_servers, "
                "kind, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    agent_id,
                    user_id,
                    name,
                    description,
                    persona_mbti,
                    default_model,
                    system_prompt,
                    config_json,
                    icon,
                    template_name,
                    color,
                    icon_name,
                    icon_url,
                    skill_package_ids,
                    published_expert_id,
                    welcome_message,
                    knowledge_base_ids,
                    mcp_servers,
                    agent_kind,
                    ts,
                    ts,
                ),
            )
            if execution_backend == "managed":
                conn.execute(
                    "INSERT INTO managed_agent_placements(agent_row_id) "
                    "SELECT id FROM agents WHERE agent_id = ?",
                    (agent_id,),
                )
            if placement is not None and creation_executor is not None:
                placement.bind_new_instance(conn, int(user_id or 0), agent_id, *creation_executor)
            if acp_placement is not None:
                placed = conn.execute(
                    "INSERT INTO acp_agents(agent_row_id, config_home, nexus_binding, engine) "
                    "SELECT id, ?, ?, ? FROM agents WHERE agent_id = ? "
                    "ON CONFLICT DO NOTHING",
                    (
                        acp_placement.config_home,
                        acp_placement.nexus_binding,
                        acp_placement.engine,
                        agent_id,
                    ),
                )
                if placed.rowcount != 1:
                    raise ValueError("ACP profile is already assigned")
        return agent_id

    def managed_agent_ids(self) -> frozenset[str]:
        """Read immutable provider placements before starting the dispatch loop."""
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT a.agent_id FROM managed_agent_placements m "
                "JOIN agents a ON a.id = m.agent_row_id"
            ).fetchall()
        return frozenset(row["agent_id"] for row in rows)

    def get(self, agent_id: str) -> AgentRow | None:
        with self._db.connect() as conn:
            r = conn.execute("SELECT * FROM agents WHERE agent_id = ?", (agent_id,)).fetchone()
        return AgentRow.from_row(r) if r else None

    # Worker-owned workspace facts for the Control directory. The row PK keeps
    # a deleted/recreated public agent ID from inheriting the previous display.
    def directory_bootstrapped(self, row_id: int) -> bool:
        return SettingsRepo(self._db).get(f"agent.directory.{row_id}.bootstrapped") == "1"

    def record_bootstrapped(self, row_id: int, ready: bool) -> None:
        SettingsRepo(self._db).set(f"agent.directory.{row_id}.bootstrapped", "1" if ready else "0")

    def record_directory_members(self, row_id: int, members: list[str]) -> None:
        SettingsRepo(self._db).set(f"agent.directory.{row_id}.members", json.dumps(members))

    def directory_members_snapshot(self, row_id: int) -> str | None:
        return SettingsRepo(self._db).get(f"agent.directory.{row_id}.members")

    def refresh_directory_members(
        self, row_id: int, members: list[str], previous: str | None
    ) -> bool:
        with self._db.transaction() as conn:
            updated = conn.execute(
                "INSERT INTO settings(key,value) SELECT ?,? FROM agents WHERE id=? "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value WHERE settings.value=?",
                (f"agent.directory.{row_id}.members", json.dumps(members), row_id, previous),
            )
            return bool(updated.rowcount)

    def directory_teams(self) -> list[AgentRow]:
        with self._db.connect() as conn:
            rows = conn.execute("SELECT * FROM agents WHERE kind='team' AND enabled=1").fetchall()
        return map_rows(rows, AgentRow)

    def list_by_user(self, user_id: int, *, include_disabled: bool = True) -> list[AgentRow]:
        sql = "SELECT * FROM agents WHERE user_id = ?"
        if not include_disabled:
            sql += " AND enabled = 1"
        sql += " ORDER BY created_at ASC, id ASC"
        with self._db.connect() as conn:
            rows = conn.execute(sql, (user_id,)).fetchall()
        return map_rows(rows, AgentRow)

    def count_by_user(
        self,
        user_id: int,
        *,
        kind: str | None = None,
        include_disabled: bool = True,
    ) -> int:
        sql = "SELECT COUNT(*) AS c FROM agents WHERE user_id = ?"
        params: list[object] = [user_id]
        if kind is not None:
            sql += " AND kind = ?"
            params.append(kind)
        if not include_disabled:
            sql += " AND enabled = 1"
        with self._db.connect() as conn:
            row = conn.execute(sql, params).fetchone()
        return int(row["c"]) if row is not None else 0

    def counts_by_users(self, user_ids: list[int]) -> dict[int, int]:
        """Count owned experts for one directory page without loading configs."""
        if not user_ids:
            return {}
        placeholders = ",".join("?" for _ in user_ids)
        with self._db.connect() as conn:
            rows = conn.execute(
                f"SELECT user_id, COUNT(*) AS c FROM agents WHERE user_id IN ({placeholders}) GROUP BY user_id",
                user_ids,
            ).fetchall()
        return {int(row["user_id"]): int(row["c"]) for row in rows}

    def list_all(self, *, include_disabled: bool = True) -> list[AgentRow]:
        sql = "SELECT * FROM agents"
        if not include_disabled:
            sql += " WHERE enabled = 1"
        sql += " ORDER BY created_at ASC, id ASC"
        with self._db.connect() as conn:
            rows = conn.execute(sql).fetchall()
        return map_rows(rows, AgentRow)

    def set_enabled(self, agent_id: str, enabled: bool) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE agents SET enabled = ?, updated_at = ? WHERE agent_id = ?",
                (bool_int(enabled), now_ts(), agent_id),
            )

    def set_shared(self, agent_id: str, shared: bool) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE agents SET is_shared = ?, updated_at = ? WHERE agent_id = ?",
                (bool_int(shared), now_ts(), agent_id),
            )

    def list_shared(self, *, exclude_user_id: int | None = None) -> list[AgentRow]:
        sql = "SELECT * FROM agents WHERE is_shared = 1 AND enabled = 1"
        params: list[object] = []
        if exclude_user_id is not None:
            sql += " AND user_id != ?"
            params.append(exclude_user_id)
        sql += " ORDER BY created_at ASC, id ASC"
        with self._db.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return map_rows(rows, AgentRow)

    def set_state(self, agent_id: str, state: str, *, error: str | None = None) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE agents SET last_state = ?, last_error = ?, updated_at = ? "
                "WHERE agent_id = ?",
                (state, error, now_ts(), agent_id),
            )

    def update_config(
        self,
        agent_id: str,
        *,
        name: str | None | object = UNSET,
        description: str | None | object = UNSET,
        persona_mbti: str | None | object = UNSET,
        default_model: str | None | object = UNSET,
        system_prompt: str | None | object = UNSET,
        config_json: str | None | object = UNSET,
        icon: str | None | object = UNSET,
        template_name: str | None | object = UNSET,
        color: str | None | object = UNSET,
        icon_name: str | None | object = UNSET,
        icon_url: str | None | object = UNSET,
        skill_package_ids: str | None | object = UNSET,
        published_expert_id: str | None | object = UNSET,
        welcome_message: str | None | object = UNSET,
        knowledge_base_ids: str | None | object = UNSET,
        mcp_servers: str | None | object = UNSET,
    ) -> None:
        fields, params = optional_updates(
            [
                ("name", name),
                ("description", description),
                ("persona_mbti", persona_mbti),
                ("default_model", default_model),
                ("system_prompt", system_prompt),
                ("config_json", config_json),
                ("icon", icon),
                ("template_name", template_name),
                ("color", color),
                ("icon_name", icon_name),
                ("icon_url", icon_url),
                ("skill_package_ids", skill_package_ids),
                ("published_expert_id", published_expert_id),
                ("welcome_message", welcome_message),
                ("knowledge_base_ids", knowledge_base_ids),
                ("mcp_servers", mcp_servers),
            ]
        )
        if not fields:
            return
        fields.append("updated_at = ?")
        params.append(now_ts())
        params.append(agent_id)
        with self._db.transaction() as conn:
            conn.execute(f"UPDATE agents SET {', '.join(fields)} WHERE agent_id = ?", params)

    def assert_deletable(self, agent_id: str) -> None:
        """Refuse retained resources before runtime or workspace cleanup begins."""
        with self._db.connect() as conn:
            assert_agent_deletable(conn, agent_id)

    def delete(self, agent_id: str) -> None:
        with self._db.transaction() as conn:
            assert_agent_deletable(conn, agent_id)
            row = conn.execute("SELECT id FROM agents WHERE agent_id=?", (agent_id,)).fetchone()
            if row is not None:
                prefix = f"agent.directory.{row['id']}."
                conn.execute(
                    "DELETE FROM settings WHERE key IN (?,?)",
                    (prefix + "bootstrapped", prefix + "members"),
                )
            conn.execute("DELETE FROM agents WHERE agent_id = ?", (agent_id,))
