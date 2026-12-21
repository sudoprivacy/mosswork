"""Fence distributed source captures and commit complete node receipts atomically."""

from __future__ import annotations

import hashlib
import json
import time
from typing import Any

from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos.source_publication import SourceConflict


class SourceShardRepo:
    def __init__(self, db: DatabasePool) -> None:
        self.db = db
        self.clock = (
            "EXTRACT(EPOCH FROM clock_timestamp())"
            if db.dialect == "postgresql"
            else "CAST(strftime('%s','now') AS INTEGER)"
        )

    def _workers(self, conn: Any) -> dict[str, str]:
        return {
            row[0]: row[1]
            for row in conn.execute(
                "SELECT node_id,incarnation FROM execution_nodes WHERE role='worker' "
                "AND state='ready' AND lease_until>" + self.clock
            ).fetchall()
        }

    def _lock(self, conn: Any, user: int, executor: tuple[str, str]) -> None:
        conn.execute("UPDATE execution_control SET id=id WHERE id=1")
        if self._workers(conn).get(executor[0]) != executor[1]:
            raise SourceConflict("resource_executor_fenced")
        conn.execute(
            "INSERT INTO resource_source_heads(user_id) VALUES(?) ON CONFLICT(user_id) DO NOTHING",
            (user,),
        )
        conn.execute("UPDATE resource_source_heads SET user_id=user_id WHERE user_id=?", (user,))

    def edit(self, user: int, executor: tuple[str, str]) -> int:
        with self.db.transaction() as conn:
            self._lock(conn, user, executor)
            editor = conn.execute(
                "SELECT node_id,incarnation FROM source_draft_editors WHERE user_id=?", (user,)
            ).fetchone()
            if editor and self._workers(conn).get(editor[0]) == editor[1]:
                raise SourceConflict("resource_source_edit_in_progress")
            conn.execute(
                "INSERT INTO source_draft_editors(user_id,node_id,incarnation) VALUES(?,?,?) "
                "ON CONFLICT(user_id) DO UPDATE SET node_id=excluded.node_id,incarnation=excluded.incarnation",
                (user, *executor),
            )
            conn.execute(
                "UPDATE resource_source_heads SET editing=1,failed=CASE WHEN editing=1 THEN 1 ELSE failed END WHERE user_id=?",
                (user,),
            )
            return int(conn.execute("SELECT COALESCE(MAX(id),0) FROM skill_packages").fetchone()[0])

    def end_edit(
        self,
        user: int,
        executor: tuple[str, str],
        success: bool,
        created: tuple[tuple[str, int], ...] = (),
        *,
        before_write: bool = False,
    ) -> int:
        with self.db.transaction() as conn:
            self._lock(conn, user, executor)
            if not conn.execute(
                "DELETE FROM source_draft_editors WHERE user_id=? AND node_id=? AND incarnation=?",
                (user, *executor),
            ).rowcount:
                raise SourceConflict("resource_executor_fenced")
            for package, instance in created:
                if not conn.execute(
                    "INSERT INTO source_package_owners(package_id,node_id) "
                    "SELECT skill_package_id,? FROM skill_packages WHERE skill_package_id=? AND id=? AND created_by=? "
                    "ON CONFLICT(package_id) DO NOTHING",
                    (executor[0], package, instance, str(user)),
                ).rowcount:
                    raise SourceConflict("resource_package_owner_conflict")
            return int(
                conn.execute(
                    "UPDATE resource_source_heads SET editing=0,"
                    "failed=CASE WHEN ?=1 THEN failed ELSE ? END,dirty_revision=dirty_revision+? "
                    "WHERE user_id=? RETURNING dirty_revision",
                    (int(before_write), int(not success), int(not before_write), user),
                ).fetchone()[0]
            )

    def _plan(self, conn: Any, user: int, executor: tuple[str, str]) -> dict[str, Any] | None:
        self._lock(conn, user, executor)
        head = conn.execute(
            "SELECT * FROM resource_source_heads WHERE user_id=?", (user,)
        ).fetchone()
        if (
            head["editing"]
            or head["failed"]
            or head["published_revision"] == head["dirty_revision"]
        ):
            return None
        policy = conn.execute(
            "SELECT s.revision FROM expert_assignment_source s JOIN users u ON u.id=s.source_user_id "
            "WHERE u.id=? AND u.role='admin' AND u.disabled=0",
            (user,),
        ).fetchone()
        if not policy:
            raise SourceConflict("resource_source_changed")
        experts = {}
        mounted = set()
        for row in conn.execute(
            "SELECT a.agent_id,a.id,p.node_id,p.version,p.state,a.skill_package_ids,a.config_json "
            "FROM agents a LEFT JOIN execution_placements p ON a.agent_id=p.agent_id AND a.id=p.instance_id "
            "AND a.user_id=p.user_id WHERE a.user_id=? AND a.enabled=1 AND a.kind='expert'",
            (user,),
        ).fetchall():
            if row[4] != "active":
                raise SourceConflict("resource_executor_fenced")
            cfg = json.loads(row[6] or "{}")
            mounts = json.loads(row[5]) if row[5] else cfg.get("skill_package_ids", [])
            experts[row[0]] = {
                "instance": row[1],
                "node": row[2],
                "version": row[3],
                "mounts": mounts,
                "disabled": cfg.get("skills_disabled", []),
            }
            mounted.update(mounts)
        packages = {}
        for row in conn.execute(
            "SELECT p.skill_package_id,p.id,p.skill_count,p.created_by,p.copy_policy,o.node_id,p.name "
            "FROM skill_packages p LEFT JOIN source_package_owners o ON o.package_id=p.skill_package_id"
        ).fetchall():
            owned = row[3] == str(user) and row[4] != "deny"
            if owned or row[0] in mounted:
                packages[row[0]] = {
                    "instance": row[1],
                    "count": row[2],
                    "owned": owned,
                    "node": row[5],
                    "name": row[6],
                }
        if mounted - packages.keys():
            raise SourceConflict("resource_mounted_package_missing")
        topology = conn.execute(
            "SELECT value FROM settings WHERE key='execution.workers'"
        ).fetchone()
        configured = set(json.loads(topology[0])) if topology else set()
        needed = {info["node"] for info in experts.values()} | {
            info["node"] for info in packages.values()
        }
        if None in needed:
            needed = (needed - {None}) | configured
        workers = self._workers(conn)
        if not needed:
            needed = {min(configured & workers.keys(), default="")}
        if not needed <= configured or not needed <= workers.keys():
            raise SourceConflict("resource_source_node_unavailable")
        return {
            "user": user,
            "generation": head["generation"],
            "revision": head["dirty_revision"],
            "policy": policy[0],
            "experts": experts,
            "packages": packages,
            "nodes": {node: workers[node] for node in needed},
        }

    def plan(self, user: int, executor: tuple[str, str]) -> dict[str, Any] | None:
        with self.db.transaction() as conn:
            return self._plan(conn, user, executor)

    @staticmethod
    def key(plan: dict[str, Any]) -> str:
        return hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()

    def _receipts(self, conn: Any, user: int, key: str) -> dict[str, str]:
        return {
            row[0]: row[1]
            for row in conn.execute(
                "SELECT node_id,digest FROM source_node_shards WHERE user_id=? AND round_id=?",
                (user, key),
            ).fetchall()
        }

    def receipts(self, plan: dict[str, Any]) -> dict[str, str]:
        with self.db.connect() as conn:
            return self._receipts(conn, plan["user"], self.key(plan))

    def stage(self, plan: dict[str, Any], executor: tuple[str, str], digest: str) -> None:
        with self.db.transaction() as conn:
            if (
                self._plan(conn, plan["user"], executor) != plan
                or plan["nodes"].get(executor[0]) != executor[1]
            ):
                raise SourceConflict("resource_source_changed")
            if not conn.execute(
                "INSERT INTO source_node_shards(user_id,node_id,round_id,digest) VALUES(?,?,?,?) "
                "ON CONFLICT(user_id,node_id) DO UPDATE SET round_id=excluded.round_id,digest=excluded.digest "
                "WHERE source_node_shards.round_id<>excluded.round_id OR source_node_shards.digest=excluded.digest",
                (plan["user"], executor[0], self.key(plan), digest),
            ).rowcount:
                raise SourceConflict("resource_source_changed")

    def commit(
        self,
        plan: dict[str, Any],
        executor: tuple[str, str],
        receipts: dict[str, str],
        owners: dict[str, str],
        digest: str,
    ) -> None:
        user = plan["user"]
        with self.db.transaction() as conn:
            if (
                self._plan(conn, user, executor) != plan
                or set(receipts) != set(plan["nodes"])
                or receipts != self._receipts(conn, user, self.key(plan))
                or owners.keys() != plan["packages"].keys()
            ):
                raise SourceConflict("resource_source_changed")
            for package, node in owners.items():
                if node not in receipts or plan["packages"][package]["node"] not in (None, node):
                    raise SourceConflict("resource_package_owner_conflict")
                conn.execute(
                    "INSERT INTO source_package_owners(package_id,node_id) VALUES(?,?) "
                    "ON CONFLICT(package_id) DO NOTHING",
                    (package, node),
                )
            now = int(time.time())
            previous = conn.execute(
                "SELECT manifest_sha256 FROM resource_source_heads WHERE user_id=?", (user,)
            ).fetchone()[0]
            generation = plan["generation"] + int(previous != digest)
            conn.execute(
                "UPDATE resource_source_heads SET generation=?,manifest_sha256=?,published_revision=?,updated_at=? WHERE user_id=?",
                (generation, digest, plan["revision"], now, user),
            )
            if previous != digest:
                conn.execute(
                    "INSERT INTO resource_source_events(user_id,generation,manifest_sha256,created_at) VALUES(?,?,?,?)",
                    (user, generation, digest, now),
                )
            if self.db.dialect == "postgresql":
                conn.execute("SELECT pg_notify('mosswork_execution','resources')")
