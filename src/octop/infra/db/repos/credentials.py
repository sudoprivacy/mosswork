"""Credential vault tables access.

Repositories never touch ``secret_blob`` — the encrypted payload belongs to
the vault adapter alone; rows here carry metadata only.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos._base import (
    DbRow,
    insert_returning_id,
    map_rows,
    now_ts,
)
from octop.infra.utils.ulid import new_ulid

__all__ = [
    "CredentialBindingRepo",
    "CredentialBindingRow",
    "CredentialRepo",
    "CredentialRow",
    "CredentialTemplateRepo",
    "RotationReminderRepo",
    "CredentialTemplateRow",
    "CredentialVersionRow",
]


def _optional(r: DbRow, key: str) -> Any:
    try:
        return r[key]
    except (KeyError, IndexError):
        return None


@dataclass(frozen=True)
class CredentialTemplateRow:
    id: int
    template_id: str
    version: int
    owner_type: str
    name_json: str
    description_json: str
    kind: str
    delivery: str
    fields_json: str
    target_policy_json: str
    consumer_types_json: str
    test_operation_json: str | None
    rotation_policy_json: str | None
    status: str
    created_by: str
    created_at: int
    updated_at: int

    revision: int = 1

    @classmethod
    def from_row(cls, r: DbRow) -> CredentialTemplateRow:
        return cls(
            id=r["id"],
            template_id=r["template_id"],
            revision=r["revision"],
            version=r["version"],
            owner_type=r["owner_type"],
            name_json=r["name_json"],
            description_json=r["description_json"],
            kind=r["kind"],
            delivery=r["delivery"],
            fields_json=r["fields_json"],
            target_policy_json=r["target_policy_json"],
            consumer_types_json=r["consumer_types_json"],
            test_operation_json=_optional(r, "test_operation_json"),
            rotation_policy_json=_optional(r, "rotation_policy_json"),
            status=r["status"],
            created_by=r["created_by"],
            created_at=r["created_at"],
            updated_at=r["updated_at"],
        )


@dataclass(frozen=True)
class CredentialRow:
    id: int
    credential_id: str
    template_id: str
    owner_user_id: int
    display_name: str
    scope_type: str
    status: str
    current_version: int
    expires_at: int | None
    created_at: int
    updated_at: int
    rotated_at: int | None
    manual_rotated_at: int | None = None

    @classmethod
    def from_row(cls, r: DbRow) -> CredentialRow:
        return cls(
            id=r["id"],
            credential_id=r["credential_id"],
            template_id=r["template_id"],
            owner_user_id=r["owner_user_id"],
            display_name=r["display_name"],
            scope_type=r["scope_type"],
            status=r["status"],
            current_version=r["current_version"],
            expires_at=_optional(r, "expires_at"),
            created_at=r["created_at"],
            updated_at=r["updated_at"],
            rotated_at=_optional(r, "rotated_at"),
            manual_rotated_at=_optional(r, "manual_rotated_at"),
        )


@dataclass(frozen=True)
class CredentialVersionRow:
    id: int
    credential_version_id: str
    credential_id: int
    version: int
    fingerprint: str
    created_by: str
    created_at: int
    retired_at: int | None

    @classmethod
    def from_row(cls, r: DbRow) -> CredentialVersionRow:
        return cls(
            id=r["id"],
            credential_version_id=r["credential_version_id"],
            credential_id=r["credential_id"],
            version=r["version"],
            fingerprint=r["fingerprint"],
            created_by=r["created_by"],
            created_at=r["created_at"],
            retired_at=_optional(r, "retired_at"),
        )


@dataclass(frozen=True)
class CredentialBindingRow:
    id: int
    binding_id: str
    credential_id: int
    consumer_type: str
    consumer_id: str
    agent_id: str | None
    user_id: int
    requirement_id: str | None
    requirement_digest: str
    binding_alias: str
    status: str
    created_by: str
    created_at: int
    updated_at: int

    scope_key: str = ""
    valid_until: int | None = None

    @classmethod
    def from_row(cls, r: DbRow) -> CredentialBindingRow:
        return cls(
            id=r["id"],
            binding_id=r["binding_id"],
            credential_id=r["credential_id"],
            consumer_type=r["consumer_type"],
            consumer_id=r["consumer_id"],
            agent_id=_optional(r, "agent_id"),
            user_id=r["user_id"],
            requirement_id=_optional(r, "requirement_id"),
            requirement_digest=r["requirement_digest"],
            binding_alias=r["binding_alias"],
            status=r["status"],
            created_by=r["created_by"],
            created_at=r["created_at"],
            updated_at=r["updated_at"],
            scope_key=_optional(r, "scope_key") or "",
            valid_until=_optional(r, "valid_until"),
        )


class TemplateChanged(Exception):
    """A previously checked template is no longer writable."""


class TemplateIdExists(Exception):
    """The template ID is already in use or reserved."""


def lock_template(db: DatabasePool, conn: Any, key: str) -> CredentialTemplateRow:
    lock = " FOR UPDATE" if db.dialect == "postgresql" else ""
    row = conn.execute(
        "SELECT * FROM credential_templates WHERE template_id=? AND deleted_at IS NULL" + lock,
        (key,),
    ).fetchone()
    if not row:
        raise TemplateChanged
    return CredentialTemplateRow.from_row(row)


def require_active_template(db: DatabasePool, conn: Any, key: str, version: int) -> None:
    current = lock_template(db, conn, key)
    if current.status != "active" or current.version != version:
        raise TemplateChanged


class CredentialTemplateRepo:
    def __init__(self, db: DatabasePool) -> None:
        self._db = db

    def create(
        self,
        *,
        template_id: str,
        owner_type: str,
        name_json: str,
        description_json: str,
        kind: str,
        delivery: str,
        fields_json: str,
        target_policy_json: str,
        consumer_types_json: str,
        test_operation_json: str | None,
        rotation_policy_json: str | None,
        created_by: str,
    ) -> CredentialTemplateRow:
        now = now_ts()
        with self._db.transaction() as conn:
            inserted = conn.execute(
                "INSERT INTO credential_templates"
                " (template_id, version, owner_type, name_json, description_json, kind,"
                "  delivery, fields_json, target_policy_json, consumer_types_json,"
                "  test_operation_json, rotation_policy_json, status, created_by,"
                "  created_at, updated_at)"
                " VALUES (?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?)"
                " ON CONFLICT (template_id) DO NOTHING RETURNING id",
                (
                    template_id,
                    owner_type,
                    name_json,
                    description_json,
                    kind,
                    delivery,
                    fields_json,
                    target_policy_json,
                    consumer_types_json,
                    test_operation_json,
                    rotation_policy_json,
                    created_by,
                    now,
                    now,
                ),
            ).fetchone()
            if inserted is None:
                raise TemplateIdExists(template_id)
        row = self.get(template_id)
        assert row is not None and row.id == inserted["id"]
        return row

    def reserved(self, template_id: str) -> bool:
        with self._db.connect() as conn:
            return (
                conn.execute(
                    "SELECT 1 FROM credential_templates WHERE template_id=?", (template_id,)
                ).fetchone()
                is not None
            )

    def dependencies(self, template_id: str) -> dict[str, int]:
        with self._db.connect() as conn:
            return self._counts(conn, template_id)

    @staticmethod
    def _counts(conn: Any, key: str) -> dict[str, int]:
        now = now_ts()
        rows = conn.execute(
            "SELECT CASE WHEN task_only=1 THEN 'temporary' ELSE scope_type END AS category, count(*) AS n "
            "FROM credentials WHERE template_id=? AND status<>'deleted' AND (task_only=0 OR expires_at>?) GROUP BY 1",
            (key, now),
        ).fetchall()
        counts = {str(r["category"]): int(r["n"]) for r in rows}
        bindings = conn.execute(
            "SELECT b.binding_id,b.status FROM credential_bindings b JOIN credentials c ON c.id=b.credential_id "
            "WHERE c.template_id=? AND (b.valid_until IS NULL OR b.valid_until>?)",
            (key, now),
        ).fetchall()
        counts["bindings"] = sum(b["status"] in ("active", "needs_review") for b in bindings)
        if bindings:
            ids = {b["binding_id"] for b in bindings}
            jobs = conn.execute(
                "SELECT credential_binding_ids FROM cron_jobs WHERE credential_binding_ids <> '[]'"
            ).fetchall()
            counts["tasks"] = sum(
                bool(ids.intersection(json.loads(job["credential_binding_ids"]))) for job in jobs
            )
        counts["requests"] = int(
            conn.execute(
                "SELECT count(*) AS n FROM credential_requests WHERE template_id=? AND closed=0 AND status='pending' AND expires_at>? AND consumer_id NOT LIKE ?",
                (key, now, "mcp:%"),
            ).fetchone()["n"]
        )
        return {name: n for name, n in counts.items() if n}

    @contextmanager
    def change(
        self, row: CredentialTemplateRow, changes: dict[str, Any], check: bool
    ) -> Iterator[dict[str, int]]:
        with self._db.transaction() as conn:
            current = lock_template(self._db, conn, row.template_id)
            if current != row:
                raise TemplateChanged
            yield self._counts(conn, row.template_id) if check else {}
            if changes:
                assignments = ", ".join(f"{k}=?" for k in changes)
                conn.execute(
                    f"UPDATE credential_templates SET {assignments}, revision=revision+1, updated_at=? WHERE template_id=?",
                    (*changes.values(), now_ts(), row.template_id),
                )

    def get(self, template_id: str) -> CredentialTemplateRow | None:
        with self._db.connect() as conn:
            r = conn.execute(
                "SELECT * FROM credential_templates WHERE template_id = ? AND deleted_at IS NULL",
                (template_id,),
            ).fetchone()
        return CredentialTemplateRow.from_row(r) if r else None

    def list(self, *, status: str | None = None) -> list[CredentialTemplateRow]:
        sql = "SELECT * FROM credential_templates WHERE deleted_at IS NULL"
        params: tuple[Any, ...] = ()
        if status:
            sql += " AND status = ?"
            params = (status,)
        sql += " ORDER BY created_at DESC, id DESC"
        with self._db.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return map_rows(rows, CredentialTemplateRow)

    def update(
        self, template_id: str, *, version: int, **columns: Any
    ) -> CredentialTemplateRow | None:
        if not columns:
            return self.get(template_id)
        assignments = ", ".join(f"{k} = ?" for k in columns)
        values = list(columns.values())
        with self._db.transaction() as conn:
            conn.execute(
                f"UPDATE credential_templates SET {assignments},"
                " version = ?, updated_at = ? WHERE template_id = ?",
                (*values, version, now_ts(), template_id),
            )
        return self.get(template_id)

    def set_status(self, template_id: str, status: str) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE credential_templates SET status = ?, updated_at = ? WHERE template_id = ?",
                (status, now_ts(), template_id),
            )


class CredentialRepo:
    def __init__(self, db: DatabasePool) -> None:
        self._db = db

    def create(
        self,
        *,
        template_id: str,
        owner_user_id: int,
        display_name: str,
        scope_type: str,
        expires_at: int | None,
        created_by: str,
        template_version: int | None = None,
    ) -> CredentialRow:
        credential_id = f"cred_{new_ulid().lower()}"
        now = now_ts()
        with self._db.transaction() as conn:
            if template_version is not None:
                require_active_template(self._db, conn, template_id, template_version)
            insert_returning_id(
                conn,
                "INSERT INTO credentials"
                " (credential_id, template_id, owner_user_id, display_name, scope_type,"
                "  status, current_version, expires_at, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, 'active', 1, ?, ?, ?)",
                (
                    credential_id,
                    template_id,
                    owner_user_id,
                    display_name,
                    scope_type,
                    expires_at,
                    now,
                    now,
                ),
            )
        row = self.get(credential_id)
        assert row is not None
        return row

    def get(self, credential_id: str) -> CredentialRow | None:
        with self._db.connect() as conn:
            r = conn.execute(
                "SELECT * FROM credentials WHERE credential_id = ?",
                (credential_id,),
            ).fetchone()
        return CredentialRow.from_row(r) if r else None

    def get_by_db_id(self, db_id: int) -> CredentialRow | None:
        with self._db.connect() as conn:
            r = conn.execute("SELECT * FROM credentials WHERE id = ?", (db_id,)).fetchone()
        return CredentialRow.from_row(r) if r else None

    def list_visible(self, user_id: int, department_id: str | None) -> list[CredentialRow]:
        # "" never matches a stored department link, so a user without a
        # department simply sees no department credentials (fail closed).
        dept = department_id or ""
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM credentials"
                " WHERE task_only = 0 AND status != 'deleted'"
                "   AND ((scope_type = 'user' AND owner_user_id = ?)"
                "     OR scope_type = 'company'"
                "     OR (scope_type = 'department' AND id IN"
                "         (SELECT credential_id FROM credential_department_links"
                "          WHERE department_id = ?)))"
                " ORDER BY created_at DESC, id DESC",
                (user_id, dept),
            ).fetchall()
        return map_rows(rows, CredentialRow)

    def list_admin(
        self, *, scope_type: str | None = None, template_id: str | None = None
    ) -> list[CredentialRow]:
        sql = "SELECT * FROM credentials WHERE task_only = 0 AND status != 'deleted'"
        params: list[Any] = []
        if scope_type:
            sql += " AND scope_type = ?"
            params.append(scope_type)
        if template_id:
            sql += " AND template_id = ?"
            params.append(template_id)
        sql += " ORDER BY created_at DESC, id DESC"
        with self._db.connect() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        return map_rows(rows, CredentialRow)

    def list_by_template(self, template_id: str) -> list[CredentialRow]:
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM credentials WHERE template_id = ? AND status != 'deleted'",
                (template_id,),
            ).fetchall()
        return map_rows(rows, CredentialRow)

    def set_current_version(self, db_id: int, version: int, *, manual: bool = False) -> None:
        """Advance current_version monotonically after a version row exists.

        The vault inserts the version row first (its own transaction); a failure
        here would leave an orphan version row that nothing references — the old
        current_version keeps serving, so this cannot break readers.
        """
        now = now_ts()
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE credentials SET current_version = ?, rotated_at = ?,"
                " manual_rotated_at = CASE WHEN ? THEN ? ELSE manual_rotated_at END,"
                " updated_at = ? WHERE id = ? AND current_version < ?",
                (version, now, manual, now, now, db_id, version),
            )

    def get_current_version(self, db_id: int) -> CredentialVersionRow | None:
        """Metadata-only row for the credential's current version (no blob)."""
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT id, credential_version_id, credential_id, version,"
                " fingerprint, created_by, created_at, retired_at"
                " FROM credential_versions WHERE credential_id = ?"
                " ORDER BY version DESC LIMIT 1",
                (db_id,),
            ).fetchone()
        return CredentialVersionRow.from_row(row) if row else None

    def set_status(self, db_id: int, status: str) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE credentials SET status = ?, updated_at = ? WHERE id = ?",
                (status, now_ts(), db_id),
            )

    def set_department_links(self, db_id: int, department_ids: list[str]) -> None:
        cleaned = sorted({d.strip() for d in department_ids if d and d.strip()})
        with self._db.transaction() as conn:
            conn.execute(
                "DELETE FROM credential_department_links WHERE credential_id = ?",
                (db_id,),
            )
            for dept in cleaned:
                conn.execute(
                    "INSERT INTO credential_department_links"
                    " (credential_id, department_id) VALUES (?, ?)",
                    (db_id, dept),
                )

    def list_department_links(self, db_id: int) -> list[str]:
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT department_id FROM credential_department_links"
                " WHERE credential_id = ? ORDER BY department_id",
                (db_id,),
            ).fetchall()
        return [str(r["department_id"]) for r in rows]

    def delete(self, db_id: int) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "DELETE FROM credential_department_links WHERE credential_id = ?",
                (db_id,),
            )
            conn.execute("DELETE FROM credential_versions WHERE credential_id = ?", (db_id,))
            conn.execute("DELETE FROM credentials WHERE id = ?", (db_id,))


class RotationReminderRepo:
    def __init__(self, db: DatabasePool) -> None:
        self._db = db

    def list_reminders(self) -> dict[str, int]:
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT credential_id, basis_at FROM credential_rotation_reminders"
            ).fetchall()
        return {r["credential_id"]: r["basis_at"] for r in rows}

    def upsert(self, credential_id: str, basis_at: int) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO credential_rotation_reminders (credential_id, basis_at, reminded_at)"
                " SELECT credential_id, ?, ? FROM credentials WHERE credential_id = ?"
                " ON CONFLICT (credential_id) DO UPDATE SET"
                " basis_at = excluded.basis_at, reminded_at = excluded.reminded_at",
                (basis_at, now_ts(), credential_id),
            )


class CredentialBindingRepo:
    def __init__(self, db: DatabasePool) -> None:
        self._db = db

    def create_or_replace(
        self,
        *,
        credential_db_id: int,
        consumer_type: str,
        consumer_id: str,
        agent_id: str | None,
        user_id: int,
        requirement_id: str | None,
        requirement_digest: str,
        binding_alias: str,
        created_by: str,
        template: CredentialTemplateRow | None = None,
        credential_version: int | None = None,
    ) -> CredentialBindingRow:
        now = now_ts()
        with self._db.transaction() as conn:
            if template is not None:
                require_active_template(self._db, conn, template.template_id, template.version)
                lock = " FOR UPDATE" if self._db.dialect == "postgresql" else ""
                current = conn.execute(
                    "SELECT current_version FROM credentials WHERE id=? AND template_id=? AND status='active' AND (expires_at IS NULL OR expires_at>?)"
                    + lock,
                    (credential_db_id, template.template_id, now),
                ).fetchone()
                if not current or (
                    credential_version is not None
                    and current["current_version"] != credential_version
                ):
                    raise TemplateChanged
            if consumer_type == "agent_skill":
                existing_skill = conn.execute(
                    "SELECT requirement_id FROM credential_bindings WHERE user_id=? AND agent_id=? "
                    "AND consumer_type='agent_skill' AND consumer_id=? AND binding_alias=? AND scope_key=''",
                    (user_id, agent_id, consumer_id, binding_alias),
                ).fetchone()
                if existing_skill and existing_skill["requirement_id"] != requirement_id:
                    raise TemplateChanged
            # Non-agent consumers can have a NULL agent_id, which SQL treats as distinct.
            existing = None
            if agent_id is None:
                existing = conn.execute(
                    "SELECT id FROM credential_bindings WHERE consumer_type=? AND consumer_id=? "
                    "AND user_id=? AND scope_key='' AND binding_alias=? AND agent_id IS NULL",
                    (consumer_type, consumer_id, user_id, binding_alias),
                ).fetchone()
            if existing is not None:
                binding_db_id = int(existing["id"])
                conn.execute(
                    "UPDATE credential_bindings SET credential_id=?, requirement_id=?, "
                    "requirement_digest=?, status='active', updated_at=? WHERE id=?",
                    (credential_db_id, requirement_id, requirement_digest, now, binding_db_id),
                )
            else:
                binding_db_id = insert_returning_id(
                    conn,
                    "INSERT INTO credential_bindings "
                    "(binding_id, credential_id, consumer_type, consumer_id, agent_id, user_id, "
                    "requirement_id, requirement_digest, binding_alias, status, created_by, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?) "
                    "ON CONFLICT (user_id,consumer_type,consumer_id,agent_id,binding_alias,scope_key) "
                    "DO UPDATE SET credential_id=excluded.credential_id, requirement_id=excluded.requirement_id, "
                    "requirement_digest=excluded.requirement_digest, status='active', updated_at=excluded.updated_at "
                    "WHERE excluded.consumer_type <> 'agent_skill' OR "
                    "credential_bindings.requirement_id = excluded.requirement_id OR "
                    "(credential_bindings.requirement_id IS NULL AND excluded.requirement_id IS NULL)",
                    (
                        f"bind_{new_ulid().lower()}",
                        credential_db_id,
                        consumer_type,
                        consumer_id,
                        agent_id,
                        user_id,
                        requirement_id,
                        requirement_digest,
                        binding_alias,
                        created_by,
                        now,
                        now,
                    ),
                )
        row = self.get_by_db_id(binding_db_id)
        assert row is not None
        return row

    def get(self, binding_id: str) -> CredentialBindingRow | None:
        with self._db.connect() as conn:
            r = conn.execute(
                "SELECT * FROM credential_bindings WHERE binding_id = ?",
                (binding_id,),
            ).fetchone()
        return CredentialBindingRow.from_row(r) if r else None

    def get_by_db_id(self, db_id: int) -> CredentialBindingRow | None:
        with self._db.connect() as conn:
            r = conn.execute("SELECT * FROM credential_bindings WHERE id = ?", (db_id,)).fetchone()
        return CredentialBindingRow.from_row(r) if r else None

    def find_active_by_alias(self, binding_alias: str, agent_id: str) -> list[CredentialBindingRow]:
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM credential_bindings"
                " WHERE binding_alias = ? AND agent_id = ? AND status = 'active'",
                (binding_alias, agent_id),
            ).fetchall()
        return map_rows(rows, CredentialBindingRow)

    def list_by_consumer(
        self,
        *,
        consumer_type: str,
        consumer_id: str,
        agent_id: str | None = None,
    ) -> list[CredentialBindingRow]:
        sql = "SELECT * FROM credential_bindings WHERE consumer_type = ? AND consumer_id = ?"
        params: list[Any] = [consumer_type, consumer_id]
        if agent_id is not None:
            sql += " AND agent_id = ?"
            params.append(agent_id)
        sql += " ORDER BY created_at DESC, id DESC"
        with self._db.connect() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        return map_rows(rows, CredentialBindingRow)

    def list_by_agent(
        self, agent_id: str, *, user_id: int | None = None
    ) -> list[CredentialBindingRow]:
        sql = "SELECT * FROM credential_bindings WHERE agent_id = ?"
        params: list[Any] = [agent_id]
        if user_id is not None:
            sql += " AND user_id = ?"
            params.append(user_id)
        sql += " ORDER BY created_at DESC, id DESC"
        with self._db.connect() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        return map_rows(rows, CredentialBindingRow)

    def list_by_credential(self, credential_db_id: int) -> list[CredentialBindingRow]:
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM credential_bindings WHERE credential_id = ?"
                " ORDER BY created_at DESC, id DESC",
                (credential_db_id,),
            ).fetchall()
        return map_rows(rows, CredentialBindingRow)

    def has_active_alias_conflict(
        self,
        *,
        agent_id: str,
        binding_alias: str,
        user_id: int | None = None,
        exclude_binding_id: str | None = None,
    ) -> bool:
        """True when another active binding already claims (agent_id, alias)."""
        sql = (
            "SELECT 1 FROM credential_bindings"
            " WHERE agent_id = ? AND binding_alias = ? AND status = 'active'"
        )
        params: list[Any] = [agent_id, binding_alias]
        sql += " AND scope_key = ''"
        if user_id is not None:
            sql += " AND user_id = ?"
            params.append(user_id)
        if exclude_binding_id:
            sql += " AND binding_id != ?"
            params.append(exclude_binding_id)
        with self._db.connect() as conn:
            return conn.execute(sql, tuple(params)).fetchone() is not None

    def repair_requirement(
        self, row: CredentialBindingRow, requirement: str, template: str
    ) -> bool:
        with self._db.transaction() as conn:
            return bool(
                conn.execute(
                    "UPDATE credential_bindings SET requirement_id=?, updated_at=? WHERE binding_id=? "
                    "AND credential_id=? AND status='active' AND requirement_id IS NULL AND scope_key='' "
                    "AND requirement_digest=? AND credential_id IN (SELECT id FROM credentials WHERE template_id=?)",
                    (
                        requirement,
                        now_ts(),
                        row.binding_id,
                        row.credential_id,
                        row.requirement_digest,
                        template,
                    ),
                ).rowcount
            )

    def mark_needs_review_if_unchanged(self, binding_id: str, previous_digest: str) -> int:
        with self._db.transaction() as conn:
            cur = conn.execute(
                "UPDATE credential_bindings SET status = 'needs_review',"
                " updated_at = ?"
                " WHERE status = 'active' AND binding_id = ? AND requirement_digest = ?",
                (now_ts(), binding_id, previous_digest),
            )
            return int(cur.rowcount or 0)

    def mark_needs_review_by_template(self, template_id: str) -> int:
        with self._db.transaction() as conn:
            cur = conn.execute(
                "UPDATE credential_bindings SET status = 'needs_review', updated_at = ?"
                " WHERE status = 'active' AND credential_id IN"
                "   (SELECT id FROM credentials WHERE template_id = ?)",
                (now_ts(), template_id),
            )
            return int(cur.rowcount or 0)

    def mark_needs_review_by_credential(self, credential_db_id: int) -> int:
        with self._db.transaction() as conn:
            cur = conn.execute(
                "UPDATE credential_bindings SET status = 'needs_review', updated_at = ?"
                " WHERE status = 'active' AND credential_id = ?",
                (now_ts(), credential_db_id),
            )
            return int(cur.rowcount or 0)

    def revoke_active_by_credential(self, credential_db_id: int) -> int:
        with self._db.transaction() as conn:
            cur = conn.execute(
                "UPDATE credential_bindings SET status = 'revoked', updated_at = ?"
                " WHERE status IN ('active', 'needs_review') AND credential_id = ?",
                (now_ts(), credential_db_id),
            )
            return int(cur.rowcount or 0)

    def set_status(self, binding_id: str, status: str) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE credential_bindings SET status = ?, updated_at = ? WHERE binding_id = ?",
                (status, now_ts(), binding_id),
            )

    def delete(self, binding_id: str) -> None:
        with self._db.transaction() as conn:
            conn.execute("DELETE FROM credential_bindings WHERE binding_id = ?", (binding_id,))
