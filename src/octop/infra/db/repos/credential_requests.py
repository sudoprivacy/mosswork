"""Transactional dialog requests and task-scoped credential grants."""

from __future__ import annotations

import hashlib
from typing import Any

from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos._base import insert_returning_id, now_ts
from octop.infra.db.repos.credentials import TemplateChanged, require_active_template
from octop.infra.utils.ulid import new_ulid


class CredentialRequestRepo:
    def __init__(self, db: DatabasePool):
        self.db = db

    def get(self, request_id: str, user_id: int) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM credential_requests WHERE request_id=? AND user_id=?",
                (request_id, user_id),
            ).fetchone()
        return dict(row) if row else None

    def for_step(self, identity: tuple[Any, ...]) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM credential_requests WHERE user_id=? AND agent_id=? AND thread_id=? "
                "AND scope_key=? AND call_id=? AND consumer_id=? AND requirement_id=?",
                identity,
            ).fetchone()
        return dict(row) if row else None

    def waiting_on_thread(self, user: int, agent: str, thread: str) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM credential_requests WHERE user_id=? AND agent_id=? AND thread_id=? "
                "AND closed=0 AND expires_at>?",
                (user, agent, thread, now_ts()),
            ).fetchall()
        return [dict(row) for row in rows]

    def open(
        self, identity: tuple[Any, ...], template: str, version: int, digest: str
    ) -> dict[str, Any]:
        with self.db.transaction() as conn:
            if not identity[5].startswith("mcp:"):
                require_active_template(self.db, conn, template, version)
            now = now_ts()
            conn.execute(
                "DELETE FROM credential_versions WHERE credential_id IN "
                "(SELECT id FROM credentials WHERE task_only=1 AND expires_at<=?)",
                (now,),
            )
            conn.execute("DELETE FROM credentials WHERE task_only=1 AND expires_at<=?", (now,))
            conn.execute("DELETE FROM credential_bindings WHERE valid_until<=?", (now,))
            conn.execute("DELETE FROM connector_dialog_grants WHERE expires_at<=?", (now,))
            conn.execute("DELETE FROM credential_requests WHERE expires_at<=?", (now,))
            conn.execute(
                "INSERT INTO credential_requests (request_id,user_id,agent_id,thread_id,scope_key,"
                "call_id,consumer_id,requirement_id,template_id,template_version,digest,expires_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING",
                (new_ulid(), *identity, template, version, digest, now + 1800),
            )
        row = self.for_step(identity)
        assert row is not None
        return row

    def cancel(self, request_id: str, user_id: int) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE credential_requests SET status='cancelled' WHERE request_id=? AND user_id=? "
                "AND status='pending'",
                (request_id, user_id),
            )

    def submit(
        self,
        row: dict[str, Any],
        *,
        blob: bytes | None,
        credential: int | None,
        credential_version: int | None = None,
        username: str,
        save: bool,
        expires: int | None,
    ) -> str:
        now = now_ts()
        scope = "" if save else row["scope_key"]
        with self.db.transaction() as conn:
            try:
                require_active_template(self.db, conn, row["template_id"], row["template_version"])
            except TemplateChanged:
                return "expired"
            if credential is not None:
                lock = " FOR UPDATE" if self.db.dialect == "postgresql" else ""
                if not conn.execute(
                    "SELECT 1 FROM credentials WHERE id=? AND template_id=? AND current_version=? "
                    "AND status='active' AND (expires_at IS NULL OR expires_at>?)" + lock,
                    (credential, row["template_id"], credential_version, now),
                ).fetchone():
                    return "expired"
            claimed = conn.execute(
                "UPDATE credential_requests SET status='submitted' WHERE request_id=? AND user_id=? "
                "AND status='pending' AND expires_at>? AND EXISTS (SELECT 1 FROM credential_templates "
                "WHERE template_id=? AND version=? AND status='active')",
                (
                    row["request_id"],
                    row["user_id"],
                    now,
                    row["template_id"],
                    row["template_version"],
                ),
            )
            if not claimed.rowcount:
                result = conn.execute(
                    "SELECT status FROM credential_requests WHERE request_id=?",
                    (row["request_id"],),
                ).fetchone()
                return (
                    str(result["status"]) if result and result["status"] != "pending" else "expired"
                )
            if blob is not None:
                credential = insert_returning_id(
                    conn,
                    "INSERT INTO credentials (credential_id,template_id,owner_user_id,display_name,scope_type,"
                    "status,current_version,expires_at,created_at,updated_at,task_only) "
                    "VALUES (?,?,?,?,'user','active',1,?,?,?,?)",
                    (
                        "cred_" + new_ulid().lower(),
                        row["template_id"],
                        row["user_id"],
                        row["template_id"],
                        expires if save else min(expires or now + 1800, now + 1800),
                        now,
                        now,
                        int(not save),
                    ),
                )
                conn.execute(
                    "INSERT INTO credential_versions (credential_version_id,credential_id,version,"
                    "secret_blob,fingerprint,created_by,created_at) VALUES (?,?,1,?,?,?,?)",
                    (new_ulid(), credential, blob, hashlib.sha256(blob).hexdigest(), username, now),
                )
            assert credential is not None
            # Keep an existing manual alias when a dialog renews the same requirement.
            prior = conn.execute(
                "SELECT binding_alias FROM credential_bindings WHERE user_id=? AND agent_id=? "
                "AND consumer_type='agent_skill' AND consumer_id=? AND requirement_id=? "
                "AND scope_key IN (?, '') ORDER BY scope_key DESC, updated_at DESC, id DESC LIMIT 1",
                (row["user_id"], row["agent_id"], row["consumer_id"], row["requirement_id"], scope),
            ).fetchone()
            alias = (
                prior["binding_alias"] if prior else f"{row['consumer_id']}:{row['requirement_id']}"
            )
            conn.execute(
                "INSERT INTO credential_bindings (binding_id,credential_id,consumer_type,consumer_id,"
                "agent_id,user_id,requirement_id,requirement_digest,binding_alias,status,created_by,"
                "created_at,updated_at,scope_key,valid_until) VALUES (?,?,'agent_skill',?,?,?,?,?,?,"
                "'active',?,?,?,?,?) ON CONFLICT(user_id,consumer_type,consumer_id,agent_id,binding_alias,scope_key) "
                "DO UPDATE SET credential_id=excluded.credential_id, requirement_id=excluded.requirement_id,"
                "requirement_digest=excluded.requirement_digest,status='active',updated_at=excluded.updated_at,"
                "valid_until=excluded.valid_until",
                (
                    "bind_" + new_ulid().lower(),
                    credential,
                    row["consumer_id"],
                    row["agent_id"],
                    row["user_id"],
                    row["requirement_id"],
                    row["digest"],
                    alias,
                    username,
                    now,
                    now,
                    scope,
                    None if save else now + 1800,
                ),
            )
        return "submitted"

    def connector_grant(
        self, user: int, agent: str, name: str, digest: str, scope: str
    ) -> bytes | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT secret_blob FROM connector_dialog_grants WHERE user_id=? AND agent_id=? "
                "AND server_name=? AND digest=? AND scope_key IN (?, '') AND (expires_at IS NULL OR expires_at>?) "
                "ORDER BY scope_key DESC LIMIT 1",
                (user, agent, name, digest, scope, now_ts()),
            ).fetchone()
        return bytes(row["secret_blob"]) if row else None

    def submit_connector(self, row: dict[str, Any], blob: bytes, save: bool) -> str:
        now = now_ts()
        with self.db.transaction() as conn:
            claim = conn.execute(
                "UPDATE credential_requests SET status='submitted' WHERE request_id=? "
                "AND user_id=? AND status='pending' AND expires_at>?",
                (row["request_id"], row["user_id"], now),
            )
            if not claim.rowcount:
                stored = conn.execute(
                    "SELECT status FROM credential_requests WHERE request_id=?",
                    (row["request_id"],),
                ).fetchone()
                return (
                    str(stored["status"]) if stored and stored["status"] != "pending" else "expired"
                )
            conn.execute(
                "INSERT INTO connector_dialog_grants(user_id,agent_id,server_name,digest,scope_key,secret_blob,expires_at) "
                "VALUES (?,?,?,?,?,?,?) ON CONFLICT(user_id,agent_id,server_name,digest,scope_key) DO UPDATE SET "
                "secret_blob=excluded.secret_blob, expires_at=excluded.expires_at",
                (
                    row["user_id"],
                    row["agent_id"],
                    row["consumer_id"][4:],
                    row["digest"],
                    "" if save else row["scope_key"],
                    blob,
                    None if save else now + 1800,
                ),
            )
        return "submitted"

    def close_scope(self, user: int, agent: str, scope: str) -> None:
        """Invalidate the completed task and remove encrypted, task-only values."""
        if not scope:
            return
        with self.db.connect() as conn:
            if not conn.execute(
                "SELECT 1 FROM credential_requests WHERE user_id=? AND agent_id=? AND scope_key=? LIMIT 1",
                (user, agent, scope),
            ).fetchone():
                return
        with self.db.transaction() as conn:
            scope_params = (user, agent, scope)
            conn.execute(
                "UPDATE credential_requests SET status='cancelled' WHERE user_id=? AND agent_id=? "
                "AND scope_key=? AND status='pending'",
                scope_params,
            )
            conn.execute(
                "UPDATE credential_requests SET closed=1 WHERE user_id=? AND agent_id=? AND scope_key=?",
                scope_params,
            )
            owned = "SELECT credential_id FROM credential_bindings WHERE user_id=? AND agent_id=? AND scope_key=?"
            ephemeral = f"SELECT id FROM credentials WHERE task_only=1 AND id IN ({owned})"
            conn.execute(
                f"DELETE FROM credential_versions WHERE credential_id IN ({ephemeral})",
                scope_params,
            )
            conn.execute(f"DELETE FROM credentials WHERE id IN ({ephemeral})", scope_params)
            conn.execute(
                "DELETE FROM credential_bindings WHERE user_id=? AND agent_id=? AND scope_key=?",
                scope_params,
            )
            conn.execute(
                "DELETE FROM connector_dialog_grants WHERE user_id=? AND agent_id=? AND scope_key=?",
                scope_params,
            )
