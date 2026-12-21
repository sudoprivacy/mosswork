"""Published source heads and automatic draft-change tracking."""

from __future__ import annotations

import re
import time
from typing import Any

from octop.infra.db.pool import DatabasePool


class SourceConflict(ValueError):
    pass


class SourcePublicationRepo:
    def __init__(self, db: DatabasePool) -> None:
        self.db = db

    def head(self, user: int) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM resource_source_heads WHERE user_id=?", (user,)
            ).fetchone()
            return dict(row) if row else None

    def _check_placements(self, conn: Any, user: int, executor: tuple[str, str]) -> None:
        clock = (
            "EXTRACT(EPOCH FROM clock_timestamp())"
            if self.db.dialect == "postgresql"
            else "CAST(strftime('%s','now') AS INTEGER)"
        )
        if (
            not conn.execute(
                "SELECT 1 FROM execution_nodes WHERE role='worker' AND state='ready' "
                "AND node_id=? AND incarnation=? AND lease_until>" + clock,
                executor,
            ).fetchone()
            or conn.execute(
                "SELECT 1 FROM agents a WHERE a.user_id=? AND a.enabled=1 AND a.kind='expert' "
                "AND NOT EXISTS (SELECT 1 FROM execution_placements p WHERE p.agent_id=a.agent_id "
                "AND p.instance_id=a.id AND p.user_id=a.user_id AND p.node_id=? AND p.state='active')",
                (user, executor[0]),
            ).fetchone()
        ):
            raise SourceConflict("resource_executor_fenced")

        if not conn.execute(
            "SELECT 1 FROM agents WHERE user_id=? AND enabled=1 AND kind='expert'", (user,)
        ).fetchone():
            first = conn.execute(
                "SELECT node_id FROM execution_nodes WHERE role='worker' AND state='ready' "
                "AND lease_until>" + clock + " ORDER BY node_id LIMIT 1"
            ).fetchone()
            if not first or first[0] != executor[0]:
                raise SourceConflict("resource_executor_fenced")

    def can_capture(self, user: int, executor: tuple[str, str]) -> bool:
        with self.db.connect() as conn:
            try:
                self._check_placements(conn, user, executor)
            except SourceConflict:
                return False
            return True

    def unplaced_experts(self, user: int) -> list[str]:
        with self.db.connect() as conn:
            return [
                row[0]
                for row in conn.execute(
                    "SELECT a.agent_id FROM agents a LEFT JOIN execution_placements p ON p.agent_id=a.agent_id "
                    "WHERE a.user_id=? AND a.enabled=1 AND a.kind='expert' AND p.agent_id IS NULL ORDER BY a.id",
                    (user,),
                ).fetchall()
            ]

    def begin(self, user: int, *, owner: tuple[str, str] | None = None) -> dict[str, Any]:
        with self.db.transaction() as conn:
            if owner is not None:
                conn.execute("UPDATE execution_control SET id=id WHERE id=1")
                self._check_placements(conn, user, owner)
            conn.execute(
                "INSERT INTO resource_source_heads(user_id) VALUES(?) ON CONFLICT(user_id) DO NOTHING",
                (user,),
            )
            conn.execute(
                "UPDATE resource_source_heads SET editing=1,failed=CASE WHEN editing=1 THEN 1 ELSE failed END,dirty_revision=dirty_revision+1 WHERE user_id=?",
                (user,),
            )
            return dict(
                conn.execute(
                    "SELECT * FROM resource_source_heads WHERE user_id=?", (user,)
                ).fetchone()
            )

    def fail(self, user: int, *, owner: tuple[str, str] | None = None) -> None:
        with self.db.transaction() as conn:
            if owner is not None:
                conn.execute("UPDATE execution_control SET id=id WHERE id=1")
                try:
                    self._check_placements(conn, user, owner)
                except SourceConflict:
                    return
            conn.execute(
                "UPDATE resource_source_heads SET editing=0,failed=1 WHERE user_id=? AND editing=1",
                (user,),
            )

    def reject_before_write(self, user: int, revision: int) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE resource_source_heads SET editing=0,"
                "failed=CASE WHEN dirty_revision=? THEN failed ELSE 1 END,"
                "dirty_revision=CASE WHEN dirty_revision=? THEN dirty_revision-1 ELSE dirty_revision END "
                "WHERE user_id=? AND editing=1",
                (revision, revision, user),
            )

    def refresh_if_clean(self, user: int, digest: str) -> None:
        """Request a fresh capture once for an outdated committed manifest."""
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE resource_source_heads SET dirty_revision=dirty_revision+1 "
                "WHERE user_id=? AND manifest_sha256=? AND published_revision=dirty_revision "
                "AND editing=0 AND failed=0",
                (user, digest),
            )

    def dirty(self) -> None:
        with self.db.transaction() as conn:
            conn.execute("UPDATE resource_source_heads SET dirty_revision=dirty_revision+1")

    def publish(
        self,
        user: int,
        *,
        generation: int,
        revision: int,
        digest: str,
        executor: tuple[str, str] | None = None,
        placed: bool = False,
    ) -> dict[str, Any]:
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("invalid_source_manifest_digest")
        with self.db.transaction() as conn:
            if executor is not None:
                # Share ordering with lease expiry and runtime-host handover.
                conn.execute("UPDATE execution_control SET id=id WHERE id=1")
                clock = (
                    "CAST(EXTRACT(EPOCH FROM clock_timestamp()) AS BIGINT)"
                    if self.db.dialect == "postgresql"
                    else "CAST(strftime('%s','now') AS INTEGER)"
                )
                if placed:
                    self._check_placements(conn, user, executor)
                elif not conn.execute(
                    "SELECT 1 FROM execution_nodes n JOIN execution_leaders l "
                    "ON l.node_id=n.node_id AND l.incarnation=n.incarnation "
                    "WHERE l.name='runtime-host' AND n.node_id=? AND n.incarnation=? "
                    "AND n.state='ready' AND n.lease_until>" + clock,
                    executor,
                ).fetchone():
                    raise SourceConflict("resource_executor_fenced")
            conn.execute(
                "UPDATE resource_source_heads SET user_id=user_id WHERE user_id=?", (user,)
            )
            row = conn.execute(
                "SELECT * FROM resource_source_heads WHERE user_id=?", (user,)
            ).fetchone()
            authorized = conn.execute(
                "SELECT 1 FROM expert_assignment_source s JOIN users u ON u.id=s.source_user_id WHERE s.source_user_id=? AND u.role='admin' AND u.disabled=0",
                (user,),
            ).fetchone()
            if (
                not row
                or not authorized
                or row["generation"] != generation
                or row["dirty_revision"] != revision
            ):
                raise SourceConflict("resource_source_changed")
            changed = row["manifest_sha256"] != digest
            next_generation = generation + int(changed)
            now = int(time.time())
            conn.execute(
                "UPDATE resource_source_heads SET generation=?,manifest_sha256=?,published_revision=?,editing=0,failed=0,updated_at=? WHERE user_id=?",
                (next_generation, digest, revision, now, user),
            )
            if changed:
                conn.execute(
                    "INSERT INTO resource_source_events(user_id,generation,manifest_sha256,created_at) VALUES(?,?,?,?)",
                    (user, next_generation, digest, now),
                )
            if self.db.dialect == "postgresql":
                conn.execute("SELECT pg_notify('mosswork_execution','resources')")
            return dict(
                conn.execute(
                    "SELECT * FROM resource_source_heads WHERE user_id=?", (user,)
                ).fetchone()
            )
