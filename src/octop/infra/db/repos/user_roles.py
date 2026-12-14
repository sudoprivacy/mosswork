"""Role templates. Users store ``role_name`` as text, not a foreign key."""

from __future__ import annotations

import builtins
import json
import sqlite3
from collections.abc import Set
from dataclasses import dataclass, replace
from typing import Any

try:
    from psycopg import errors as pg_errors
except ImportError:  # pragma: no cover - optional PostgreSQL driver
    pg_errors = None  # type: ignore[assignment]

from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos._base import DbRow, insert_returning_id, map_rows, now_ts
from octop.infra.utils.ulid import new_ulid

ADMIN_USER_ROLE_ID = "admin"
SEEDED_USER_ROLE_ID = "user"
EXTERNAL_EVENT_USER_ROLE_ID = "external_event_user"
BUILTIN_USER_ROLE_IDS = frozenset(
    {ADMIN_USER_ROLE_ID, SEEDED_USER_ROLE_ID, EXTERNAL_EVENT_USER_ROLE_ID}
)


class InvalidPromoRole(ValueError):
    """The selected role cannot be granted to a campaign account."""


class RoleInUse(ValueError):
    def __init__(self, references: dict[str, int]) -> None:
        super().__init__("role has active references")
        self.references = references


def parse_string_list(raw: object) -> builtins.list[str]:
    if isinstance(raw, list):
        return [str(item) for item in raw]
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw or "[]")
        except (ValueError, TypeError):
            return []
        if isinstance(parsed, list):
            return [str(item) for item in parsed]
    return []


def parse_policies(raw: object) -> builtins.list[tuple[str, str]]:
    """Return enabled policies. A missing name means that policy is off."""
    items: object
    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, str):
        try:
            items = json.loads(raw or "[]")
        except (ValueError, TypeError):
            return []
    else:
        return []
    if not isinstance(items, list):
        return []
    out: builtins.list[tuple[str, str]] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        value = item.get("value")
        text = str(value).strip() if value is not None else ""
        if not name or not text or name in seen:
            continue
        seen.add(name)
        out.append((name, text))
    return out


def dump_policies(policies: builtins.list[tuple[str, str]]) -> str:
    payload = [{"name": name, "value": value} for name, value in policies if name and value]
    return json.dumps(payload, ensure_ascii=False)


def _is_unique_violation(exc: BaseException) -> bool:
    if isinstance(exc, sqlite3.IntegrityError):
        return "unique" in str(exc).lower()
    return pg_errors is not None and isinstance(exc, pg_errors.UniqueViolation)


def _unique_conflict(exc: BaseException) -> str:
    if "user_role_id" in str(exc).lower():
        return "id_taken"
    return "name_taken"


@dataclass(frozen=True)
class UserRoleRow:
    id: int
    user_role_id: str
    user_role_name: str
    description: str | None
    permissions: builtins.list[str]
    policies: builtins.list[tuple[str, str]]
    created_at: int
    updated_at: int
    avatar_icon: str | None = None
    promo_managed: bool = False

    @classmethod
    def from_row(cls, row: DbRow) -> UserRoleRow:
        keys = set(row.keys())
        raw_icon = row["avatar_icon"] if "avatar_icon" in keys else None
        avatar_icon = str(raw_icon).strip() if isinstance(raw_icon, str) else ""
        return cls(
            id=int(row["id"]),
            user_role_id=str(row["user_role_id"]),
            user_role_name=str(row["user_role_name"]),
            description=(
                str(row["description"]).strip() or None if row["description"] is not None else None
            ),
            permissions=parse_string_list(row["permissions"]),
            policies=parse_policies(row["policies"]),
            created_at=int(row["created_at"]),
            updated_at=int(row["updated_at"]),
            avatar_icon=avatar_icon or None,
            promo_managed="promo_managed" in keys and bool(row["promo_managed"]),
        )

    @property
    def is_admin(self) -> bool:
        return self.user_role_id == ADMIN_USER_ROLE_ID

    @property
    def is_event_role(self) -> bool:
        return self.user_role_id == EXTERNAL_EVENT_USER_ROLE_ID

    def can_grant_on_claim(self, allowed: Set[str]) -> bool:
        return (
            not self.is_admin
            and not self.policy_value("workspace_root_dir")
            and set(self.permissions) <= allowed
        )

    def policy_value(self, name: str) -> str | None:
        for key, value in self.policies:
            if key == name:
                return value
        return None


class UserRoleRepo:
    def __init__(self, db: DatabasePool) -> None:
        self._db = db

    def list_all(self) -> builtins.list[UserRoleRow]:
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM user_role ORDER BY "
                "CASE user_role_id WHEN 'admin' THEN 0 WHEN 'user' THEN 1 "
                "WHEN 'external_event_user' THEN 2 ELSE 3 END, "
                "user_role_name, id"
            ).fetchall()
        return map_rows(rows, UserRoleRow)

    def get(self, user_role_id: str) -> UserRoleRow | None:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM user_role WHERE user_role_id = ?",
                (user_role_id,),
            ).fetchone()
        return UserRoleRow.from_row(row) if row else None

    def lock_template(self, conn: Any, role_id: str, *, shared: bool = False) -> UserRoleRow | None:
        lock = (
            (" FOR SHARE" if shared else " FOR UPDATE") if self._db.dialect == "postgresql" else ""
        )
        row = conn.execute(
            "SELECT * FROM user_role WHERE user_role_id = ?" + lock, (role_id,)
        ).fetchone()
        return UserRoleRow.from_row(row) if row else None

    def lock_event_role(self, conn: Any) -> UserRoleRow:
        role = self.lock_template(conn, EXTERNAL_EVENT_USER_ROLE_ID, shared=True)
        if role is None:
            raise InvalidPromoRole
        return role

    @staticmethod
    def promo_references(conn: Any, role_id: str) -> dict[str, int]:
        now = now_ts()
        row = conn.execute(
            """
            SELECT (SELECT COUNT(*) FROM users WHERE role = ? AND promo_registered = 1) AS members,
              (SELECT COUNT(*) FROM promo_campaigns WHERE grant_role_id = ? AND status <> 'ended'
               AND (ends_at IS NULL OR ends_at > ?)) AS campaigns,
              (SELECT COUNT(*) FROM promo_vouchers v JOIN promo_campaigns c ON c.id = v.campaign_id
               WHERE v.grant_role_id = ? AND v.status = 'unclaimed' AND c.status <> 'ended'
               AND (c.ends_at IS NULL OR c.ends_at > ?)) AS vouchers
            """,
            (role_id, role_id, now, role_id, now),
        ).fetchone()
        return {key: int(row[key]) for key in ("members", "campaigns", "vouchers")}

    def get_by_name(self, user_role_name: str) -> UserRoleRow | None:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM user_role WHERE user_role_name = ?",
                (user_role_name,),
            ).fetchone()
        return UserRoleRow.from_row(row) if row else None

    def create(
        self,
        *,
        user_role_name: str,
        description: str | None = None,
        permissions: builtins.list[str],
        policies: builtins.list[tuple[str, str]],
        user_role_id: str | None = None,
        promo_managed: bool = False,
    ) -> UserRoleRow:
        ts = now_ts()
        public_id = user_role_id or new_ulid()
        if user_role_id is not None and self.get(user_role_id) is not None:
            raise ValueError("id_taken")
        try:
            with self._db.transaction() as conn:
                insert_returning_id(
                    conn,
                    "INSERT INTO user_role("
                    "user_role_id, user_role_name, description, permissions, policies, "
                    "created_at, updated_at, promo_managed"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        public_id,
                        user_role_name,
                        description,
                        json.dumps(permissions, ensure_ascii=False),
                        dump_policies(policies),
                        ts,
                        ts,
                        int(promo_managed),
                    ),
                )
        except Exception as exc:
            if _is_unique_violation(exc):
                raise ValueError(_unique_conflict(exc)) from exc
            raise
        row = self.get(public_id)
        assert row is not None
        return row

    def update(
        self,
        user_role_id: str,
        *,
        user_role_name: str | None = None,
        description: str | None | object = ...,
        permissions: builtins.list[str] | None = None,
        policies: builtins.list[tuple[str, str]] | None = None,
        avatar_icon: str | None | object = ...,
        grantable_permissions: Set[str] = frozenset(),
        require_current_grantable: bool = False,
    ) -> UserRoleRow | None:
        current = self.get(user_role_id)
        if current is None:
            return None
        fields: list[str] = []
        params: list[object] = []
        if user_role_name is not None:
            fields.append("user_role_name = ?")
            params.append(user_role_name)
        if description is not ...:
            fields.append("description = ?")
            params.append(description)
        if permissions is not None:
            fields.append("permissions = ?")
            params.append(json.dumps(permissions, ensure_ascii=False))
        if policies is not None:
            fields.append("policies = ?")
            params.append(dump_policies(policies))
        if avatar_icon is not ...:
            fields.append("avatar_icon = ?")
            params.append(avatar_icon)
        if not fields:
            return current
        fields.append("updated_at = ?")
        params.append(now_ts())
        params.append(user_role_id)
        try:
            with self._db.transaction() as conn:
                locked = self.lock_template(conn, user_role_id)
                if locked is None:
                    return None
                if require_current_grantable and not locked.can_grant_on_claim(
                    grantable_permissions
                ):
                    raise InvalidPromoRole
                after = replace(
                    locked,
                    permissions=locked.permissions if permissions is None else permissions,
                    policies=locked.policies if policies is None else policies,
                )
                if not after.can_grant_on_claim(grantable_permissions) and (
                    locked.is_event_role
                    or locked.promo_managed
                    or any(self.promo_references(conn, user_role_id).values())
                ):
                    raise InvalidPromoRole
                conn.execute(
                    f"UPDATE user_role SET {', '.join(fields)} WHERE user_role_id = ?",
                    params,
                )
                if permissions is not None or user_role_name is not None:
                    # The communication identity outbox observes writes to users.
                    conn.execute(
                        "UPDATE users SET permissions = ?, role_name = ? "
                        "WHERE role = ? AND (promo_registered = 1 OR role = ?)",
                        (
                            json.dumps(after.permissions),
                            user_role_name or locked.user_role_name,
                            user_role_id,
                            EXTERNAL_EVENT_USER_ROLE_ID,
                        ),
                    )
        except Exception as exc:
            if _is_unique_violation(exc):
                raise ValueError("name_taken") from exc
            raise
        return self.get(user_role_id)

    def delete(self, user_role_id: str, *, require_unassigned: bool = False) -> bool:
        with self._db.transaction() as conn:
            self.lock_template(conn, user_role_id)
            refs = self.promo_references(conn, user_role_id)
            if any(refs.values()):
                raise RoleInUse(refs)
            if (
                require_unassigned
                and conn.execute(
                    "SELECT 1 FROM users WHERE role = ? LIMIT 1", (user_role_id,)
                ).fetchone()
            ):
                raise RoleInUse({})
            cur = conn.execute(
                "DELETE FROM user_role WHERE user_role_id = ?",
                (user_role_id,),
            )
            return int(cur.rowcount or 0) > 0


def role_assignment_for(
    db: DatabasePool,
    user_role_id: str,
) -> tuple[str, str | None, builtins.list[str], builtins.list[tuple[str, str]]] | None:
    """Defaults from one role template.

    Returns ``(user_role_id, user_role_name, permissions, policies)``, or ``None``
    when that template no longer exists. Permission keys are filtered to those the
    running build knows, so a template saved by a newer build cannot smuggle in
    unknown keys.
    """
    from octop.infra.users.permissions import PERMISSIONS

    role = UserRoleRepo(db).get(user_role_id)
    if role is None:
        return None
    permissions = [key for key in role.permissions if key in PERMISSIONS]
    return role.user_role_id, role.user_role_name, permissions, list(role.policies)


def seeded_user_role_assignment(
    db: DatabasePool,
) -> tuple[str, str | None, builtins.list[str], builtins.list[tuple[str, str]]] | None:
    """Defaults from the preset user role, when that role still exists.

    Returns ``(user_role_id, user_role_name, permissions, policies)``. ``None`` means the
    preset was deleted, and new SSO or CLI users keep an empty permission set.
    """
    return role_assignment_for(db, SEEDED_USER_ROLE_ID)
