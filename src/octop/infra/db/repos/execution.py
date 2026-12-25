"""Durable admission, fencing and receipts shared by all execution transports.

Mutations lock one small admission row. This gives portable short transactions,
global limits and commit-ordered outbox IDs; no network/file work runs in here.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from urllib.parse import urlsplit

from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos.usage import enterprise_token_total
from octop.infra.utils.error_context import execution_request_id
from octop.infra.utils.ulid import new_ulid

TERMINAL = frozenset({"completed", "failed", "cancelled"})
MAX_PAYLOAD = 1024 * 1024
NODE_LEASE_SECONDS = 30

# The receipt and session lock survive the executor. Only proof for the exact
# generation rules out further use of an execution slot by an unknown run.
_STOPPED_UNKNOWN = (
    "(r.state='unknown' AND EXISTS (SELECT 1 FROM execution_stops s "
    "WHERE s.node_id=r.node_id AND s.incarnation=r.incarnation))"
)
EXECUTION_SLOT_SQL = (
    "r.operation<>'desktop' AND r.state IN ('running','awaiting_approval','cancel_requested','unknown') "
    f"AND NOT {_STOPPED_UNKNOWN}"
)
# A cold start may not have reached reserve_sandbox yet. Account for one
# future sandbox per claimed agent until its physical reservation is recorded.
_ADMISSION_CTES = (
    f"WITH held AS (SELECT r.agent_id,r.node_id FROM execution_runs r WHERE {EXECUTION_SLOT_SQL}), "
    "allocated AS (SELECT agent_id,node_id FROM execution_sandboxes UNION ALL "
    "SELECT DISTINCT h.agent_id,h.node_id FROM held h WHERE NOT EXISTS ("
    "SELECT 1 FROM execution_sandboxes s WHERE s.node_id=h.node_id AND s.agent_id=h.agent_id)) "
)
_AGENT_SLOT_SQL = (
    "COALESCE((SELECT c.tasks_per_sandbox FROM execution_node_capacity c WHERE c.node_id=?),1) > "
    "(SELECT COUNT(*) FROM held h WHERE h.agent_id=r.agent_id AND h.node_id=?)"
)
_SANDBOX_AVAILABLE_SQL = (
    "(EXISTS (SELECT 1 FROM allocated s WHERE s.agent_id=r.agent_id AND s.node_id=?) OR "
    "COALESCE((SELECT c.sandbox_slots FROM execution_node_capacity c WHERE c.node_id=?),1) > "
    "(SELECT COUNT(*) FROM allocated s WHERE s.node_id=?))"
)


class ExecutionConflict(ValueError):
    pass


class _SandboxFull(ExecutionConflict):
    def __init__(self, node: str) -> None:
        super().__init__("execution_capacity_exceeded")
        self.node = node


def wire(value: Any, *, limit: int = MAX_PAYLOAD) -> str:
    result = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    if len(result.encode()) > limit:
        raise ExecutionConflict("execution_payload_too_large")
    return result


class ExecutionRepo:
    def __init__(self, db: DatabasePool) -> None:
        self.db = db

    def _now(self, conn: Any) -> int:
        sql = (
            "SELECT CAST(EXTRACT(EPOCH FROM clock_timestamp()) AS BIGINT)"
            if self.db.dialect == "postgresql"
            else "SELECT CAST(strftime('%s','now') AS INTEGER)"
        )
        return int(conn.execute(sql).fetchone()[0])

    @contextmanager
    def placement_transaction(self) -> Iterator[Any]:
        try:
            with self.db.transaction() as conn:
                yield conn
        except _SandboxFull as exc:
            # A rejected placement must roll back (including a new agent), but
            # its request for an idle sandbox must reach the affected worker.
            with self.db.transaction() as conn:
                self._request_reclaim(conn, self._now(conn), exc.node)
            raise

    @contextmanager
    def _transaction(self, *, notify: bool = True) -> Iterator[tuple[Any, int]]:
        with self.placement_transaction() as conn:
            conn.execute("UPDATE execution_control SET id=id WHERE id=1")
            yield conn, self._now(conn)
            if notify and self.db.dialect == "postgresql":
                # Payload is intentionally constant: no content, identity or secrets.
                conn.execute("SELECT pg_notify('mosswork_execution','changed')")

    def configure(self, *, running: int, models: int = 0, queued: int, user_queued: int) -> None:
        if min(running, queued, user_queued) < 1 or running > 65536 or models < 0:
            raise ValueError("invalid_execution_limits")
        with self._transaction() as (conn, _):
            conn.execute(
                "UPDATE execution_control SET max_running=?,max_models=?,max_queued=?,max_user_queued=? WHERE id=1",
                (running, models, queued, user_queued),
            )

    def mode(self) -> str | None:
        with self.db.connect() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key='execution.mode'").fetchone()
            return str(row[0]) if row else None

    def configure_sandbox_budget(self, *, total: int, sandbox: int) -> None:
        if not 6 * 1024**2 <= sandbox <= total <= 1024**5:
            raise ValueError("invalid_sandbox_memory_budget")
        with self._transaction() as (conn, _):
            old = conn.execute("SELECT * FROM execution_sandbox_budget WHERE id=1").fetchone()
            if (old["limit_bytes"], old["sandbox_bytes"]) == (total, sandbox):
                return
            if (
                conn.execute(
                    "SELECT 1 FROM execution_nodes WHERE role<>'web' AND state<>'stopped' LIMIT 1"
                ).fetchone()
                or conn.execute("SELECT 1 FROM execution_sandboxes LIMIT 1").fetchone()
            ):
                raise ExecutionConflict("executor_stop_unconfirmed")
            conn.execute(
                "UPDATE execution_sandbox_budget SET limit_bytes=?,sandbox_bytes=?,pressure_until=0 WHERE id=1",
                (total, sandbox),
            )

    def sandbox_budget(self) -> dict[str, int]:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT b.*, (SELECT COALESCE(SUM(memory_bytes),0) FROM execution_sandboxes) AS used_bytes "
                "FROM execution_sandbox_budget b WHERE id=1"
            ).fetchone()
            return {key: int(value) for key, value in dict(row).items()}

    def agent_container_counts(self, agent_ids: list[str]) -> dict[str, int]:
        """Count all allocated containers, including temporary read-only ones."""
        counts: dict[str, int] = {}
        with self.db.connect() as conn:
            for offset in range(0, len(agent_ids), 500):
                batch = agent_ids[offset : offset + 500]
                marks = ",".join("?" for _ in batch)
                rows = conn.execute(
                    "SELECT agent_id,COUNT(*) FROM execution_sandboxes "
                    f"WHERE agent_id IN ({marks}) GROUP BY agent_id",
                    batch,
                ).fetchall()
                counts.update({row[0]: row[1] for row in rows})
        return counts

    def sandbox_capacity_snapshot(self, *, include_experts: bool = False) -> list[dict[str, Any]]:
        # Read details and totals in one statement so concurrent starts cannot skew them.
        fields = (
            ",s.agent_id,a.name AS agent_name,s.memory_bytes,s.container_name"
            if include_experts
            else ""
        )
        details = (
            "LEFT JOIN execution_sandboxes s ON s.node_id=n.node_id "
            "LEFT JOIN agents a ON a.agent_id=s.agent_id "
            if include_experts
            else ""
        )
        order = ",a.name,s.agent_id" if include_experts else ""
        with self.db.connect() as conn:
            rows = conn.execute(
                "WITH reserved AS (SELECT node_id,COUNT(*) AS slots,SUM(memory_bytes) AS bytes "
                "FROM execution_sandboxes GROUP BY node_id), "
                "workers AS (SELECT * FROM execution_nodes WHERE role='worker') "
                "SELECT b.limit_bytes,b.sandbox_bytes,"
                "(SELECT COALESCE(SUM(bytes),0) FROM reserved) AS reserved_bytes,"
                "EXISTS (SELECT 1 FROM settings WHERE key='execution.mode' AND value='distributed-v1') AS tracked,"
                "EXISTS (SELECT 1 FROM settings WHERE key='execution.placement_cutoff') AS placements,"
                "n.node_id,n.state,n.updated_at,n.lease_until,c.sandbox_slots,c.sandbox_memory_bytes,"
                f"COALESCE(r.slots,0) AS reserved_slots{fields} "
                "FROM execution_sandbox_budget b LEFT JOIN workers n ON 1=1 "
                "LEFT JOIN execution_node_capacity c ON c.node_id=n.node_id "
                "LEFT JOIN reserved r ON r.node_id=n.node_id "
                f"{details}WHERE b.id=1 ORDER BY n.node_id{order}"
            ).fetchall()
            return [dict(row) for row in rows]

    def running_task_count(self, node: str) -> int:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM execution_runs "
                "WHERE node_id=? AND state='running' AND operation<>'desktop'",
                (node,),
            ).fetchone()
            return int(row[0])

    def sandbox_memory(self, node: str) -> int:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT sandbox_memory_bytes FROM execution_node_capacity WHERE node_id=?",
                (node,),
            ).fetchone()
            if row and int(row[0]) > 0:
                return int(row[0])
            row = conn.execute(
                "SELECT sandbox_bytes FROM execution_sandbox_budget WHERE id=1"
            ).fetchone()
            return int(row[0]) if row else 0

    @staticmethod
    def _request_reclaim(conn: Any, now: int, node: str) -> None:
        conn.execute(
            "INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET "
            "value=excluded.value WHERE settings.value<?",
            (f"execution.sandbox_pressure.{node}", f"{now + 30:020d}", f"{now + 5:020d}"),
        )

    def sandbox_pressure(self, node: str | None = None) -> bool:
        with self.db.connect() as conn:
            now = self._now(conn)
            row = conn.execute(
                "SELECT 1 FROM execution_sandbox_budget WHERE id=1 AND ((pressure_until>=? "
                "AND (SELECT COALESCE(SUM(memory_bytes),0) FROM execution_sandboxes)+COALESCE("
                "(SELECT sandbox_memory_bytes FROM execution_node_capacity WHERE node_id=?),sandbox_bytes)>limit_bytes) "
                "OR EXISTS (SELECT 1 FROM execution_node_capacity c JOIN settings p "
                "ON p.key='execution.sandbox_pressure.' || c.node_id WHERE c.node_id=COALESCE(?,c.node_id) "
                "AND p.value>=? AND c.sandbox_slots <= "
                "(SELECT COUNT(*) FROM execution_sandboxes s WHERE s.node_id=c.node_id)))",
                (now, node, node, f"{now:020d}"),
            ).fetchone()
            return bool(row)

    def reserve_sandbox(
        self,
        node: str,
        incarnation: str,
        agent: str,
        name: str,
        memory: int,
        *,
        volume: str | None = None,
    ) -> str | None:
        token, _ = self.reserve_sandbox_with_reason(
            node, incarnation, agent, name, memory, volume=volume
        )
        return token

    def reserve_sandbox_with_reason(
        self,
        node: str,
        incarnation: str,
        agent: str,
        name: str,
        memory: int,
        *,
        volume: str | None = None,
    ) -> tuple[str | None, str | None]:
        """Reserve the full cgroup limit before Docker I/O, including initialization.

        None requests cooperative idle reclamation. It commits the pressure signal;
        raising inside this transaction would silently roll that signal back.
        Reservations never expire with a lease, nor with an uncertain Docker call.
        """
        if not name or memory < 6 * 1024**2:
            raise ValueError("invalid_sandbox_reservation")
        with self._transaction() as (conn, now):
            self._node(conn, now, node, incarnation, ready=True)
            row = conn.execute("SELECT user_id FROM agents WHERE agent_id=?", (agent,)).fetchone()
            if row and self._topology(conn):
                self._own_agent(conn, now, int(row[0] or 0), node, incarnation, agent)
                if volume is not None:
                    placement = conn.execute(
                        "SELECT volume_name FROM execution_placements WHERE agent_id=?", (agent,)
                    ).fetchone()
                    if placement and placement[0] not in (None, volume):
                        raise ExecutionConflict("workspace_volume_mismatch")
                    if placement and placement[0] is None:
                        conn.execute(
                            "UPDATE execution_placements SET volume_name=? WHERE agent_id=?",
                            (volume, agent),
                        )
            budget = conn.execute("SELECT * FROM execution_sandbox_budget WHERE id=1").fetchone()
            capacity = conn.execute(
                "SELECT sandbox_memory_bytes FROM execution_node_capacity WHERE node_id=?",
                (node,),
            ).fetchone()
            expected_memory = (
                int(capacity[0])
                if capacity and int(capacity[0]) > 0
                else int(budget["sandbox_bytes"])
            )
            if memory != expected_memory or not budget["limit_bytes"]:
                raise ExecutionConflict("sandbox_budget_uninitialized")
            old = conn.execute(
                "SELECT * FROM execution_sandboxes WHERE container_name=?", (name,)
            ).fetchone()
            if old:
                if (old["node_id"], old["incarnation"], old["agent_id"], old["memory_bytes"]) != (
                    node,
                    incarnation,
                    agent,
                    memory,
                ):
                    raise ExecutionConflict("sandbox_reservation_conflict")
                return str(old["token"]), None
            used = conn.execute(
                "SELECT COALESCE(SUM(memory_bytes),0) FROM execution_sandboxes"
            ).fetchone()[0]
            local_full = conn.execute(
                "SELECT 1 FROM execution_node_capacity c WHERE c.node_id=? AND "
                "(SELECT COUNT(*) FROM execution_sandboxes s WHERE s.node_id=c.node_id)>=c.sandbox_slots "
                "AND EXISTS (SELECT 1 FROM settings WHERE key='execution.placement_cutoff')",
                (node,),
            ).fetchone()
            memory_full = used + memory > budget["limit_bytes"]
            if local_full:
                self._request_reclaim(conn, now, node)
                if memory_full:
                    conn.execute(
                        "UPDATE execution_sandbox_budget SET pressure_until=? WHERE id=1",
                        (now + 30,),
                    )
                return None, "both" if memory_full else "node_slots_full"
            if memory_full:
                conn.execute(
                    "UPDATE execution_sandbox_budget SET pressure_until=? WHERE id=1", (now + 30,)
                )
                return None, "shared_memory_full"
            token = new_ulid()
            conn.execute(
                "INSERT INTO execution_sandboxes(container_name,node_id,incarnation,agent_id,memory_bytes,token) VALUES(?,?,?,?,?,?)",
                (name, node, incarnation, agent, memory, token),
            )
            return token, None

    def release_sandbox(self, node: str, incarnation: str, name: str, token: str) -> None:
        """Only a verified stop of both the private and init containers releases RAM."""
        with self._transaction() as (conn, _):
            released = conn.execute(
                "DELETE FROM execution_sandboxes WHERE container_name=? AND node_id=? AND incarnation=? AND token=?",
                (name, node, incarnation, token),
            )
            if released.rowcount:
                conn.execute(
                    "DELETE FROM settings WHERE key=?", (f"execution.sandbox_pressure.{node}",)
                )

    def sandboxes(self, node: str, incarnation: str) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            if not self._has_sandbox_schema(conn):
                return []
            return [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM execution_sandboxes WHERE node_id=? AND incarnation=?",
                    (node, incarnation),
                ).fetchall()
            ]

    def _has_sandbox_schema(self, conn: Any) -> bool:
        # A new maintenance CLI must be able to prove OLD workers stopped
        # before init is permitted to apply the unreleased-v29 schema repair.
        sql = (
            "SELECT 1 FROM information_schema.tables WHERE table_schema=current_schema() AND table_name='execution_sandboxes'"
            if self.db.dialect == "postgresql"
            else "SELECT 1 FROM sqlite_master WHERE type='table' AND name='execution_sandboxes'"
        )
        return bool(conn.execute(sql).fetchone())

    def topology(self) -> dict[str, str]:
        with self.db.connect() as conn:
            return self._topology(conn)

    @staticmethod
    def _topology(conn: Any) -> dict[str, str]:
        row = conn.execute("SELECT value FROM settings WHERE key='execution.workers'").fetchone()
        return json.loads(row[0]) if row else {}

    @classmethod
    def _worker_addresses(cls, conn: Any) -> dict[str, tuple[str, str]]:
        """Map node ID to (origin URL, host:port) from the configured topology."""
        result: dict[str, tuple[str, str]] = {}
        for node, origin in cls._topology(conn).items():
            if not isinstance(origin, str):
                continue
            parts = urlsplit(origin)
            if not parts.hostname:
                continue
            address = f"{parts.hostname}:{parts.port}" if parts.port else parts.hostname
            result[node] = (origin, address)
        return result

    def configure_topology(self, workers: dict[str, str]) -> None:
        """Change shard membership only after every old runtime has stop proof."""
        if not workers or len(workers) > 16:
            raise ValueError("invalid_worker_topology")
        with self._transaction() as (conn, _):
            if conn.execute(
                "SELECT 1 FROM execution_nodes WHERE role<>'web' AND state<>'stopped' LIMIT 1"
            ).fetchone():
                if self._topology(conn) == workers:
                    return
                raise ExecutionConflict("executor_stop_unconfirmed")
            # A full stopped-domain initialization also refreshes ownership
            # after an employee/admin role change with unchanged node membership.
            conn.execute("DELETE FROM execution_owners")
            conn.execute(
                "INSERT INTO settings(key,value) VALUES('execution.workers',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (wire(workers),),
            )

    def initialize_dynamic_workers(self, site: str) -> None:
        """Bootstrap a new site exactly once. Never replace an installed topology."""
        with self._transaction() as (conn, _):
            row = conn.execute(
                "SELECT value FROM settings WHERE key='execution.dynamic_site'"
            ).fetchone()
            if row:
                if row[0] != site:
                    raise ExecutionConflict("worker_site_mismatch")
                return
            if not site or self._topology(conn):
                raise ExecutionConflict("worker_topology_mismatch")
            conn.execute(
                "INSERT INTO settings(key,value) VALUES('execution.dynamic_site',?)", (site,)
            )
            conn.execute(
                "INSERT INTO settings(key,value) VALUES('execution.workers','{}') ON CONFLICT(key) DO NOTHING"
            )

    @staticmethod
    def _require_dynamic_site(conn: Any, site: str) -> None:
        if not conn.execute(
            "SELECT 1 FROM settings WHERE key='execution.dynamic_site' AND value=?", (site,)
        ).fetchone():
            raise ExecutionConflict("worker_site_mismatch")
        if conn.execute("SELECT 1 FROM settings WHERE key='execution.upgrade_batch'").fetchone():
            raise ExecutionConflict("worker_upgrade_in_progress")

    def issue_join_code(self, site: str, digest: str) -> int:
        with self._transaction(notify=False) as (conn, now):
            self._require_dynamic_site(conn, site)
            # A completed enrollment keeps its own retry proof, independent of code expiry.
            for row in conn.execute(
                "SELECT key,value FROM settings WHERE key LIKE 'execution.join!_code.%' ESCAPE '!'"
            ).fetchall():
                if json.loads(row[1])["expires"] <= now:
                    conn.execute("DELETE FROM settings WHERE key=?", (row[0],))
            expires = now + 1800
            conn.execute(
                "INSERT INTO settings(key,value) VALUES(?,?)",
                ("execution.join_code." + digest, wire({"site": site, "expires": expires})),
            )
            return expires

    def revoke_join_code(self, site: str, digest: str) -> None:
        with self._transaction(notify=False) as (conn, now):
            self._require_dynamic_site(conn, site)
            key = "execution.join_code." + digest
            row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            issued = json.loads(row[0]) if row else {}
            if (
                issued.get("site") != site
                or issued.get("used")
                or issued.get("revoked")
                or issued["expires"] <= now
            ):
                raise ExecutionConflict("invalid_worker_join_code")
            issued["revoked"] = now
            conn.execute("UPDATE settings SET value=? WHERE key=?", (wire(issued), key))

    def remove_worker(self, site: str, node: str) -> None:
        """Retire credentials only after fencing and checking every persistent owner."""
        with self._transaction() as (conn, now):
            self._require_dynamic_site(conn, site)
            topology = self._topology(conn)
            enrollment = self._enrollment(conn, node)
            if node not in topology or not enrollment:
                raise ExecutionConflict("unknown_worker")
            if conn.execute("SELECT 1 FROM execution_nodes WHERE node_id=?", (node,)).fetchone():
                self._require_worker_stopped(conn, node)
            elif not enrollment["request_id"]:
                # Imported legacy identities may have existed outside this database.
                raise ExecutionConflict("executor_stop_unconfirmed")
            if conn.execute(
                "SELECT 1 FROM execution_placements WHERE node_id=? "
                "UNION ALL SELECT 1 FROM execution_owners WHERE node_id=? "
                "UNION ALL SELECT 1 FROM execution_workspaces WHERE node_id=? "
                "UNION ALL SELECT 1 FROM execution_sandboxes WHERE node_id=? "
                "UNION ALL SELECT 1 FROM execution_device_connections WHERE node_id=? AND state='connected' "
                "UNION ALL SELECT 1 FROM source_package_owners WHERE node_id=? "
                "UNION ALL SELECT 1 FROM source_draft_editors WHERE node_id=? "
                "UNION ALL SELECT 1 FROM source_node_shards WHERE node_id=? "
                "UNION ALL SELECT 1 FROM execution_runs WHERE node_id=? "
                "AND state NOT IN ('completed','cancelled','failed') LIMIT 1",
                (node,) * 9,
            ).fetchone():
                raise ExecutionConflict("worker_still_in_use")
            employees = self._employee_topology(conn)
            if node in employees:
                if len(employees) > 1:
                    # Removing an item from a modulo-based legacy shard list reassigns other users.
                    raise ExecutionConflict("worker_shard_migration_required")
                ready = conn.execute(
                    "SELECT node_id FROM execution_nodes WHERE role='worker' AND state='ready' "
                    "AND lease_until>? ORDER BY node_id LIMIT 1",
                    (now,),
                ).fetchone()
                conn.execute(
                    "UPDATE settings SET value=? WHERE key='execution.employee_nodes'",
                    (wire([ready[0]] if ready else []),),
                )
            del topology[node]
            conn.execute(
                "UPDATE settings SET value=? WHERE key='execution.workers'", (wire(topology),)
            )
            policy = self._resource_policy(conn)
            policy.pop(node, None)
            self._set_dynamic_limits(conn, policy)
            conn.execute(
                "DELETE FROM settings WHERE key IN (?,?)",
                ("execution.enrollment." + node, "execution.starting." + node),
            )
            conn.execute(
                "INSERT INTO settings(key,value) VALUES(?,?)",
                ("execution.removed_worker." + node, wire({"site": site, "removed": now})),
            )

    @staticmethod
    def _enrollment(conn: Any, node: str) -> dict[str, Any]:
        row = conn.execute(
            "SELECT value FROM settings WHERE key=?", ("execution.enrollment." + node,)
        ).fetchone()
        return json.loads(row[0]) if row else {}

    def accepts_worker(self, node: str, digest: str) -> bool:
        with self.db.connect() as conn:
            return bool(digest) and hmac.compare_digest(
                self._enrollment(conn, node).get("digest", ""), digest
            )

    def enroll_worker(
        self,
        site: str,
        node: str,
        origin: str,
        resources: dict[str, int],
        digest: str,
        *,
        request_id: str = "",
        code_digest: str = "",
    ) -> None:
        """Reserve one identity. A retry needs the original, locally persisted credential."""
        with self._transaction() as (conn, now):
            self._require_dynamic_site(conn, site)
            current = self._enrollment(conn, node)
            desired = {"origin": origin, "resources": resources}
            if current:
                if not hmac.compare_digest(current["digest"], digest):
                    raise ExecutionConflict("worker_identity_conflict")
                if request_id and (
                    current["request_id"] != request_id
                    or not hmac.compare_digest(current["code_digest"], code_digest)
                ):
                    raise ExecutionConflict("worker_identity_conflict")
                if current["desired"] == desired:
                    return
                registered = conn.execute(
                    "SELECT 1 FROM execution_nodes WHERE node_id=?", (node,)
                ).fetchone()
                if registered or not current["request_id"]:
                    if request_id:
                        raise ExecutionConflict("worker_identity_conflict")
                    self._require_worker_stopped(conn, node)
                else:
                    topology = self._topology(conn)
                    topology[node] = origin
                    conn.execute(
                        "UPDATE settings SET value=? WHERE key='execution.workers'",
                        (wire(topology),),
                    )
                reserved = conn.execute(
                    "SELECT COUNT(*),COALESCE(SUM(memory_bytes),0) FROM execution_sandboxes WHERE node_id=?",
                    (node,),
                ).fetchone()
                if (
                    reserved[0] > resources["sandbox_slots"]
                    or reserved[1] > resources["sandbox_slots"] * resources["sandbox_memory"]
                ):
                    raise ExecutionConflict("sandbox_memory_exhausted")
            else:
                code_key = "execution.join_code." + code_digest
                row = conn.execute("SELECT value FROM settings WHERE key=?", (code_key,)).fetchone()
                issued = json.loads(row[0]) if row else {}
                if (
                    not request_id
                    or issued.get("site") != site
                    or issued.get("used")
                    or issued.get("revoked")
                ):
                    raise ExecutionConflict("invalid_worker_join_code")
                if issued["expires"] <= now:
                    raise ExecutionConflict("worker_join_code_expired")
                if (
                    node in self._topology(conn)
                    or conn.execute(
                        "SELECT 1 FROM settings WHERE key=?", ("execution.removed_worker." + node,)
                    ).fetchone()
                    or conn.execute(
                        "SELECT 1 FROM execution_nodes WHERE node_id=?", (node,)
                    ).fetchone()
                ):
                    raise ExecutionConflict("worker_identity_conflict")
                self._add_worker(conn, node, origin)
                issued["used"] = now
                issued["node"] = node
                conn.execute("UPDATE settings SET value=? WHERE key=?", (wire(issued), code_key))
                current = {"request_id": request_id, "digest": digest, "code_digest": code_digest}
            running = resources["sandbox_slots"] * resources["tasks_per_sandbox"]
            memory = resources["sandbox_slots"] * resources["sandbox_memory"]
            for other, address in self._topology(conn).items():
                if other == node:
                    continue
                pending = self._enrollment(conn, other)["desired"]
                if origin in (address, pending["origin"]):
                    raise ExecutionConflict("worker_identity_conflict")
                limits = pending["resources"]
                running += limits["sandbox_slots"] * limits["tasks_per_sandbox"]
                memory += limits["sandbox_slots"] * limits["sandbox_memory"]
            if running > 65536 or memory > 1024**5:
                raise ExecutionConflict("execution_capacity_exceeded")
            current["desired"] = desired
            conn.execute(
                "INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                ("execution.enrollment." + node, wire(current)),
            )

    def _activate_worker(self, conn: Any, node: str, desired: dict[str, Any]) -> None:
        topology = self._topology(conn)
        topology[node] = desired["origin"]
        policy = self._resource_policy(conn)
        policy[node] = desired["resources"]
        self._set_dynamic_limits(conn, policy)
        conn.execute("UPDATE settings SET value=? WHERE key='execution.workers'", (wire(topology),))
        if not self._employee_topology(conn):
            conn.execute(
                "UPDATE settings SET value=? WHERE key='execution.employee_nodes'", (wire([node]),)
            )
        conn.execute("UPDATE execution_nodes SET state='ready' WHERE node_id=?", (node,))

    @staticmethod
    def _set_dynamic_limits(conn: Any, policy: dict[str, dict[str, int]]) -> None:
        running = sum(r["sandbox_slots"] * r["tasks_per_sandbox"] for r in policy.values())
        memory = sum(r["sandbox_slots"] * r["sandbox_memory"] for r in policy.values())
        if running > 65536 or memory > 1024**5:
            raise ExecutionConflict("execution_capacity_exceeded")
        conn.execute(
            "INSERT INTO settings(key,value) VALUES('execution.worker_resources',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (wire(policy),),
        )
        # The shared schema requires a positive limit; zero live nodes still admit no jobs.
        conn.execute("UPDATE execution_control SET max_running=? WHERE id=1", (max(1, running),))
        conn.execute(
            "UPDATE execution_sandbox_budget SET limit_bytes=?,sandbox_bytes=?,pressure_until=0 WHERE id=1",
            (memory, max((r["sandbox_memory"] for r in policy.values()), default=0)),
        )

    def _worker_for(self, conn: Any, user: int | None) -> str | None:
        nodes = self._employee_topology(conn)
        if not nodes:
            return None
        row = (
            conn.execute("SELECT role FROM users WHERE id=?", (user,)).fetchone() if user else None
        )
        return (
            nodes[0] if not row or row[0] == "admin" else nodes[(int(user or 0) - 1) % len(nodes)]
        )

    def worker_for(self, user: int | None) -> str | None:
        with self.db.connect() as conn:
            return self._worker_for(conn, user)

    def enable_placements(self) -> None:
        with self._transaction() as (conn, _):
            if not conn.execute(
                "SELECT 1 FROM settings WHERE key='execution.placement_cutoff'"
            ).fetchone():
                for old in conn.execute(
                    "SELECT n.node_id,n.incarnation FROM execution_nodes n JOIN execution_stops s ON s.node_id=n.node_id AND s.incarnation=n.incarnation WHERE n.role='worker' AND n.state='stopped'"
                ).fetchall():
                    conn.execute(
                        "INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO NOTHING",
                        (f"execution.legacy_stop.{old['node_id']}", old["incarnation"]),
                    )
            conn.execute(
                "INSERT INTO settings(key,value) VALUES('execution.cluster_id',?) ON CONFLICT(key) DO NOTHING",
                (new_ulid(),),
            )
            highest = conn.execute("SELECT COALESCE(MAX(id),0) FROM agents").fetchone()[0]
            conn.execute(
                "INSERT INTO settings(key,value) VALUES('execution.employee_nodes',?) ON CONFLICT(key) DO NOTHING",
                (wire(sorted(self._topology(conn))),),
            )
            conn.execute(
                "INSERT INTO settings(key,value) VALUES('execution.placement_cutoff',?) ON CONFLICT(key) DO NOTHING",
                (str(highest),),
            )

    def _employee_topology(self, conn: Any) -> list[str]:
        row = conn.execute(
            "SELECT value FROM settings WHERE key='execution.employee_nodes'"
        ).fetchone()
        return list(json.loads(row[0])) if row else sorted(self._topology(conn))

    def stage_legacy(self, agents: tuple[str, ...]) -> int:
        """Keep a maintenance batch on its original shards, requiring its original volumes."""
        if not agents or len(agents) > 1000 or len(set(agents)) != len(agents):
            raise ValueError("invalid_workspace_batch")
        with self._transaction() as (conn, _):
            cutoff = conn.execute(
                "SELECT value FROM settings WHERE key='execution.placement_cutoff'"
            ).fetchone()
            if not cutoff:
                raise ExecutionConflict("workspace_migration_required")
            for agent in agents:
                row = conn.execute(
                    "SELECT id,user_id FROM agents WHERE agent_id=?", (agent,)
                ).fetchone()
                if not row or row["id"] > int(cutoff[0]):
                    raise ExecutionConflict("workspace_placement_unavailable")
                user = int(row["user_id"] or 0)
                node = self._worker_for(conn, user)
                if (
                    not node
                    or not conn.execute(
                        "SELECT 1 FROM execution_stops s JOIN settings x ON x.value=s.incarnation WHERE s.node_id=? AND x.key=?",
                        (node, f"execution.legacy_stop.{node}"),
                    ).fetchone()
                ):
                    raise ExecutionConflict("executor_stop_unconfirmed")
                previous = conn.execute(
                    "SELECT node_id,version,state FROM execution_placements WHERE instance_id=?",
                    (row["id"],),
                ).fetchone()
                if previous and (previous[0], previous[1], previous[2]) != (node, 1, "active"):
                    raise ExecutionConflict("workspace_placement_unavailable")
                if not previous:
                    conn.execute(
                        "INSERT INTO execution_placements(agent_id,instance_id,user_id,node_id,version,state) VALUES(?,?,?,?,1,'active')",
                        (agent, row["id"], user, node),
                    )
                conn.execute(
                    "INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO NOTHING",
                    (f"execution.legacy.{row['id']}", node),
                )
                conn.execute(
                    "INSERT INTO execution_run_placements SELECT run_id,?,1 FROM execution_runs WHERE agent_id=? AND state='queued' AND operation<>'desktop' AND node_id IS NULL ON CONFLICT(run_id) DO NOTHING",
                    (row["id"], agent),
                )
            return len(agents)

    def add_worker(self, node: str, origin: str) -> None:
        with self._transaction() as (conn, _):
            if conn.execute("SELECT 1 FROM settings WHERE key='execution.dynamic_site'").fetchone():
                raise ExecutionConflict("dynamic_worker_enrollment_required")
            if self._resource_policy(conn) and self._topology(conn).get(node) != origin:
                raise ExecutionConflict("signed_worker_resources_required")
            self._add_worker(conn, node, origin)

    def _add_worker(self, conn: Any, node: str, origin: str) -> None:
        if not conn.execute(
            "SELECT 1 FROM settings WHERE key='execution.placement_cutoff'"
        ).fetchone():
            raise ExecutionConflict("workspace_migration_required")
        topology = self._topology(conn)
        if topology.get(node) == origin:
            return
        if not node or node in topology or origin in topology.values() or len(topology) >= 16:
            raise ValueError("invalid_worker_topology")
        topology[node] = origin
        conn.execute("UPDATE settings SET value=? WHERE key='execution.workers'", (wire(topology),))

    @staticmethod
    def _resource_policy(conn: Any) -> dict[str, dict[str, int]]:
        row = conn.execute(
            "SELECT value FROM settings WHERE key='execution.worker_resources'"
        ).fetchone()
        return json.loads(row[0]) if row else {}

    @staticmethod
    def _require_worker_stopped(conn: Any, node: str) -> None:
        if not conn.execute(
            "SELECT 1 FROM execution_nodes n JOIN execution_stops s "
            "ON s.node_id=n.node_id AND s.incarnation=n.incarnation "
            "WHERE n.role='worker' AND n.node_id=? AND n.state='stopped'",
            (node,),
        ).fetchone():
            raise ExecutionConflict(f"executor_stop_unconfirmed: {node}")

    def require_worker_stopped(self, node: str) -> None:
        with self.db.connect() as conn:
            self._require_worker_stopped(conn, node)

    def sync_worker_resources(
        self,
        topology: dict[str, str],
        resources: dict[str, dict[str, int]],
        *,
        revoked: frozenset[str] = frozenset(),
        add_worker: str | None = None,
        configure_worker: str | None = None,
        memory_limit: int | None = None,
    ) -> dict[str, int]:
        """Apply one signed topology and its admission limits under the scheduler lock."""
        if (
            not resources
            or resources.keys() & revoked
            or resources.keys() | revoked != topology.keys()
            or (add_worker and configure_worker)
        ):
            raise ValueError("invalid_worker_topology")
        running = sum(r["sandbox_slots"] * r["tasks_per_sandbox"] for r in resources.values())
        total = sum(r["sandbox_slots"] * r["sandbox_memory"] for r in resources.values())
        sandbox = max(r["sandbox_memory"] for r in resources.values())
        if memory_limit is not None:
            total = memory_limit
        if not 1 <= running <= 65536 or not 6 * 1024**2 <= sandbox <= total <= 1024**5:
            raise ValueError("invalid_execution_limits")
        with self._transaction() as (conn, _):
            if conn.execute("SELECT 1 FROM settings WHERE key='execution.dynamic_site'").fetchone():
                raise ExecutionConflict("dynamic_worker_enrollment_required")
            if add_worker:
                if add_worker not in resources:
                    raise ValueError("invalid_worker_topology")
                self._add_worker(conn, add_worker, topology[add_worker])
            if self._topology(conn) != topology:
                raise ExecutionConflict("worker_topology_mismatch")
            if configure_worker:
                if configure_worker not in resources:
                    raise ValueError("invalid_worker_topology")
                self._require_worker_stopped(conn, configure_worker)
            for node in revoked:
                if conn.execute(
                    "SELECT 1 FROM execution_nodes WHERE node_id=?", (node,)
                ).fetchone():
                    self._require_worker_stopped(conn, node)
            old = self._resource_policy(conn)
            for node, desired in resources.items():
                if node in old:
                    if old[node] != desired and node != configure_worker:
                        raise ExecutionConflict(f"worker_reconfiguration_required: {node}")
                    continue
                # Upgrade from the three-field policy. A matching live node is safe.
                row = conn.execute(
                    "SELECT c.sandbox_slots,c.tasks_per_sandbox,c.sandbox_memory_bytes "
                    "FROM execution_nodes n LEFT JOIN execution_node_capacity c "
                    "ON n.node_id=c.node_id WHERE n.role='worker' AND n.node_id=?",
                    (node,),
                ).fetchone()
                if row and desired != {
                    "sandbox_slots": row[0],
                    "tasks_per_sandbox": row[1],
                    "sandbox_memory": row[2],
                    "sandbox_nano_cpus": 1_000_000_000,
                    "sandbox_pids_limit": 128,
                }:
                    self._require_worker_stopped(conn, node)
            before = conn.execute(
                "SELECT c.max_running,b.limit_bytes,b.sandbox_bytes "
                "FROM execution_control c JOIN execution_sandbox_budget b ON c.id=b.id WHERE c.id=1"
            ).fetchone()
            if (
                running < before[0]
                and conn.execute(
                    f"SELECT COUNT(*) FROM execution_runs r WHERE {EXECUTION_SLOT_SQL}"
                ).fetchone()[0]
                > running
            ):
                raise ExecutionConflict("execution_capacity_exceeded")
            if (
                total < before[1]
                and conn.execute(
                    "SELECT COALESCE(SUM(memory_bytes),0) FROM execution_sandboxes"
                ).fetchone()[0]
                > total
            ):
                raise ExecutionConflict("sandbox_memory_exhausted")
            if running != before[0]:
                conn.execute("UPDATE execution_control SET max_running=? WHERE id=1", (running,))
            if (total, sandbox) != (before[1], before[2]):
                conn.execute(
                    "UPDATE execution_sandbox_budget SET limit_bytes=?,sandbox_bytes=?,pressure_until=0 WHERE id=1",
                    (total, sandbox),
                )
            conn.execute(
                "INSERT INTO settings(key,value) VALUES('execution.worker_resources',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (wire(resources),),
            )
            return {
                "previous_max_running": int(before[0]),
                "max_running": running,
                "previous_limit_bytes": int(before[1]),
                "limit_bytes": total,
            }

    def _placement(self, conn: Any, now: int, agent: str, user: int | None) -> Any:
        cutoff = conn.execute(
            "SELECT value FROM settings WHERE key='execution.placement_cutoff'"
        ).fetchone()
        if not cutoff or not agent:
            return None
        instance = conn.execute(
            "SELECT id,user_id FROM agents WHERE agent_id=?", (agent,)
        ).fetchone()
        if instance is None:
            return None
        if int(instance[1] or 0) != int(user or 0):
            raise ExecutionConflict("runtime_owner_mismatch")
        placed = conn.execute(
            "SELECT * FROM execution_placements WHERE agent_id=?", (agent,)
        ).fetchone()
        if placed:
            if (placed["instance_id"], placed["user_id"], placed["state"]) != (
                instance[0],
                int(user or 0),
                "active",
            ):
                raise ExecutionConflict("workspace_placement_unavailable")
            return placed
        if instance[0] <= int(cutoff[0]):
            raise ExecutionConflict("workspace_migration_required")
        target = self._placement_candidate(conn, now, user)
        conn.execute(
            "INSERT INTO execution_placements(agent_id,instance_id,user_id,node_id,version,state) VALUES(?,?,?,?,1,'active')",
            (agent, instance[0], int(user or 0), target),
        )
        return conn.execute(
            "SELECT * FROM execution_placements WHERE agent_id=?", (agent,)
        ).fetchone()

    def _placement_candidate(
        self, conn: Any, now: int, user: int | None, *, required: str | None = None
    ) -> str:
        rows = conn.execute(
            f"{_ADMISSION_CTES}"
            "SELECT n.node_id, COALESCE(c.running_slots,1) - (SELECT COUNT(*) FROM held h "
            "WHERE h.node_id=n.node_id) AS free_runs, "
            "COALESCE(c.sandbox_slots,1) - (SELECT COUNT(*) FROM allocated s WHERE s.node_id=n.node_id) AS free_sandboxes, "
            "(SELECT COUNT(*) FROM execution_placements p WHERE p.node_id=n.node_id AND p.user_id=?) AS affinity, "
            "(SELECT COUNT(*) FROM execution_placements p WHERE p.node_id=n.node_id) AS assigned "
            "FROM execution_nodes n LEFT JOIN execution_node_capacity c ON c.node_id=n.node_id "
            "WHERE n.role='worker' AND n.state='ready' AND n.lease_until>?",
            (user, now),
        ).fetchall()
        topology = self._topology(conn)
        available = [
            row
            for row in rows
            if row["node_id"] in topology
            and (required is None or row["node_id"] == required)
            and row["free_runs"] > 0
        ]
        if not available:
            raise ExecutionConflict("execution_capacity_exceeded" if rows else "executor_fenced")
        eligible = [row for row in available if row["free_sandboxes"] > 0]
        chosen = min(
            eligible or available,
            key=lambda row: (
                not row["affinity"],
                -row["free_runs"],
                -row["free_sandboxes"],
                row["assigned"],
                row["node_id"],
            ),
        )
        if not eligible:
            raise _SandboxFull(chosen["node_id"])
        return str(chosen["node_id"])

    def claim_invited_expert(self, node: str, incarnation: str) -> tuple[int, str] | None:
        """Lease one signup to a live Worker with space for its new instance."""
        with self.db.connect() as conn:
            if not conn.execute(
                "SELECT 1 FROM settings WHERE key LIKE 'invite.default.%' LIMIT 1"
            ).fetchone():
                return None
        with self._transaction(notify=False) as (conn, now):
            self._node(conn, now, node, incarnation, ready=True)
            deadline = f"{now:020d}"
            row = conn.execute(
                "SELECT key FROM settings WHERE key LIKE ? AND value<=? ORDER BY value,key LIMIT 1",
                ("invite.default.%", deadline),
            ).fetchone()
            if row is None:
                return None
            key = row[0]
            _, _, account, agent = key.split(".")
            user = int(account)
            try:
                self._placement_candidate(conn, now, user, required=node)
            except _SandboxFull:
                self._request_reclaim(conn, now, node)
                return None
            except ExecutionConflict as exc:
                if str(exc) == "execution_capacity_exceeded":
                    return None
                raise
            conn.execute("UPDATE settings SET value=? WHERE key=?", (f"{now + 60:020d}", key))
            return user, agent

    def route_creation(self, user: int) -> str:
        with self._transaction(notify=False) as (conn, now):
            node = self._placement_candidate(conn, now, user)
            return self._topology(conn)[node]

    def bind_new_instance(
        self, conn: Any, user: int, agent: str, node: str, incarnation: str
    ) -> None:
        conn.execute("UPDATE execution_control SET id=id WHERE id=1")
        now = self._now(conn)
        if self._node(conn, now, node, incarnation, ready=True)["role"] != "worker":
            raise ExecutionConflict("executor_role_invalid")
        self._placement_candidate(conn, now, user, required=node)
        conn.execute(
            "INSERT INTO execution_placements(agent_id,instance_id,user_id,node_id,version,state) SELECT agent_id,id,?,?,1,'active' FROM agents WHERE agent_id=? AND COALESCE(user_id,0)=?",
            (user, node, agent, user),
        )

    def runtime_grant(self, user: int, agent: str) -> dict[str, Any]:
        with self._transaction(notify=False) as (conn, now):
            placed = self._placement(conn, now, agent, user)
            if not placed:
                raise ExecutionConflict("workspace_placement_unavailable")
            node = placed["node_id"]
            origin = self._route_node(conn, now, node)
            incarnation = conn.execute(
                "SELECT incarnation FROM execution_nodes WHERE node_id=?", (node,)
            ).fetchone()[0]
            return {
                **{
                    key: placed[key]
                    for key in ("user_id", "agent_id", "instance_id", "node_id", "version")
                },
                "origin": origin,
                "incarnation": incarnation,
            }

    def workspace_inventory(self, node: str | None = None) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            result = []
            installed = conn.execute(
                "SELECT 1 FROM information_schema.tables WHERE table_schema=current_schema() AND table_name='execution_placements'"
                if self.db.dialect == "postgresql"
                else "SELECT 1 FROM sqlite_master WHERE type='table' AND name='execution_placements'"
            ).fetchone()
            for row in conn.execute(
                "SELECT a.agent_id,a.id AS instance_id,a.user_id,p.node_id,p.volume_name,p.version,p.state "
                "FROM agents a LEFT JOIN execution_placements p ON p.instance_id=a.id ORDER BY a.id"
                if installed
                else "SELECT agent_id,id AS instance_id,user_id,NULL AS node_id,NULL AS volume_name,NULL AS version,NULL AS state FROM agents ORDER BY id"
            ).fetchall():
                item = dict(row)
                item["legacy_node"] = self._worker_for(conn, row["user_id"])
                if node is None or (item["node_id"] or item["legacy_node"]) == node:
                    result.append(item)
            return result

    def freeze_workspace(self, agent: str, target: str, source_boot: str) -> dict[str, Any]:
        with self._transaction() as (conn, now):
            cluster = conn.execute(
                "SELECT value FROM settings WHERE key='execution.cluster_id'"
            ).fetchone()
            cutoff = conn.execute(
                "SELECT value FROM settings WHERE key='execution.placement_cutoff'"
            ).fetchone()
            instance = conn.execute(
                "SELECT id,user_id FROM agents WHERE agent_id=?", (agent,)
            ).fetchone()
            if not cluster or not cutoff or not instance or target not in self._topology(conn):
                raise ExecutionConflict("workspace_placement_unavailable")
            key = f"execution.freeze.{instance[0]}"
            previous = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            if previous:
                challenge = json.loads(previous[0])
                if (target, source_boot) != (challenge["target_node"], challenge["source_boot"]):
                    raise ExecutionConflict("recovery_identity_conflict")
                return dict(challenge)
            placed = conn.execute(
                "SELECT * FROM execution_placements WHERE instance_id=?", (instance[0],)
            ).fetchone()
            if not placed and instance[0] > int(cutoff[0]):
                raise ExecutionConflict("workspace_placement_unavailable")
            source = placed["node_id"] if placed else self._worker_for(conn, instance[1])
            observed = conn.execute(
                "SELECT incarnation,state FROM execution_nodes WHERE node_id=? AND role='worker'",
                (source,),
            ).fetchone()
            stopped = conn.execute(
                "SELECT 1 FROM execution_stops WHERE node_id=? AND incarnation=?",
                (source, source_boot),
            ).fetchone()
            if not observed or observed[0] != source_boot and not (not placed and stopped):
                raise ExecutionConflict("executor_stop_unconfirmed")
            if conn.execute(
                "SELECT 1 FROM execution_runs WHERE agent_id=? AND state IN ('running','awaiting_approval','cancel_requested')",
                (agent,),
            ).fetchone():
                raise ExecutionConflict("workspace_busy")
            if placed:
                conn.execute(
                    "UPDATE execution_placements SET state='frozen' WHERE instance_id=?",
                    (instance[0],),
                )
            else:
                conn.execute(
                    "INSERT INTO execution_placements(agent_id,instance_id,user_id,node_id,version,state) VALUES(?,?,?,?,1,'frozen')",
                    (agent, instance[0], int(instance[1] or 0), source),
                )
            challenge = {
                "cluster": cluster[0],
                "recovery_id": new_ulid(),
                "agent_id": agent,
                "instance_id": instance[0],
                "user_id": int(instance[1] or 0),
                "source_node": source,
                "source_boot": source_boot,
                "source_version": int(placed["version"]) if placed else 1,
                "target_node": target,
                "frozen_at": now,
            }
            conn.execute("INSERT INTO settings(key,value) VALUES(?,?)", (key, wire(challenge)))
            return challenge

    def activate_restored_workspace(self, proof: dict[str, Any], receipt: str) -> int:
        """Commit a restoration certificate verified by the offline recovery command."""
        challenge = proof["challenge"]
        instance = challenge["instance_id"]
        version = challenge["source_version"]
        with self._transaction() as (conn, now):
            prior = conn.execute(
                "SELECT evidence FROM execution_workspace_recoveries WHERE recovery_id=?",
                (challenge["recovery_id"],),
            ).fetchone()
            if prior:
                if prior[0] != receipt:
                    raise ExecutionConflict("recovery_identity_conflict")
                return int(version) + 1
            key = f"execution.freeze.{instance}"
            frozen = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            if (
                not frozen
                or json.loads(frozen[0]) != challenge
                or not challenge["frozen_at"] <= proof["verified_at"] <= now
                or now - proof["verified_at"] > 900
            ):
                raise ExecutionConflict("recovery_evidence_invalid")
            placed = conn.execute(
                "SELECT * FROM execution_placements WHERE instance_id=?", (instance,)
            ).fetchone()
            if (
                not placed
                or (
                    placed["state"],
                    placed["version"],
                    placed["agent_id"],
                    placed["user_id"],
                    placed["node_id"],
                )
                != (
                    "frozen",
                    version,
                    challenge["agent_id"],
                    challenge["user_id"],
                    challenge["source_node"],
                )
                or placed["volume_name"] not in (None, proof["volume_name"])
            ):
                raise ExecutionConflict("workspace_volume_mismatch")
            if not conn.execute(
                "SELECT 1 FROM execution_stops WHERE node_id=? AND incarnation=?",
                (challenge["source_node"], challenge["source_boot"]),
            ).fetchone():
                raise ExecutionConflict("executor_stop_unconfirmed")
            target = self._node(
                conn, now, challenge["target_node"], proof["target_boot"], ready=True
            )
            if target["role"] != "worker" or (target["node_id"], target["incarnation"]) == (
                challenge["source_node"],
                challenge["source_boot"],
            ):
                raise ExecutionConflict("executor_fenced")
            self._placement_candidate(conn, now, placed["user_id"], required=target["node_id"])
            conn.execute(
                "INSERT INTO execution_workspace_recoveries VALUES(?,?,?,?,?,?,?)",
                (
                    challenge["recovery_id"],
                    instance,
                    version,
                    challenge["source_node"],
                    challenge["target_node"],
                    receipt,
                    now,
                ),
            )
            conn.execute(
                "UPDATE execution_placements SET state='active',version=version+1,node_id=?,volume_name=? WHERE instance_id=?",
                (target["node_id"], proof["volume_name"], instance),
            )
            queued = conn.execute(
                "SELECT run_id FROM execution_runs WHERE agent_id=? AND state='queued' AND node_id IS NULL",
                (challenge["agent_id"],),
            ).fetchall()
            for row in queued:
                conn.execute(
                    "INSERT INTO execution_run_placements VALUES(?,?,?) ON CONFLICT(run_id) DO UPDATE SET placement_version=excluded.placement_version WHERE execution_run_placements.instance_id=excluded.instance_id",
                    (row[0], instance, version + 1),
                )
            conn.execute("DELETE FROM settings WHERE key=?", (key,))
            return int(version) + 1

    def requires_restored_volume(self, agent: str) -> bool:
        with self.db.connect() as conn:
            return bool(
                conn.execute(
                    "SELECT 1 FROM execution_placements p WHERE p.agent_id=? AND (EXISTS "
                    "(SELECT 1 FROM execution_workspace_recoveries r WHERE r.instance_id=p.instance_id) "
                    "OR EXISTS (SELECT 1 FROM settings s WHERE s.key IN ('execution.volume.' || CAST(p.instance_id AS TEXT), 'execution.legacy.' || CAST(p.instance_id AS TEXT))))",
                    (agent,),
                ).fetchone()
            )

    def record_volume(self, agent: str, volume: str, node: str, incarnation: str) -> None:
        with self._transaction(notify=False) as (conn, now):
            placed = conn.execute(
                "SELECT instance_id,user_id,volume_name FROM execution_placements WHERE agent_id=?",
                (agent,),
            ).fetchone()
            if placed:
                self._own_agent(conn, now, placed["user_id"], node, incarnation, agent)
                if placed["volume_name"] != volume:
                    raise ExecutionConflict("workspace_volume_mismatch")
                conn.execute(
                    "INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO NOTHING",
                    (f"execution.volume.{placed['instance_id']}", volume),
                )

    def route_agent(self, user: int | None, agent: str) -> str | None:
        with self._transaction() as (conn, now):
            placed = self._placement(conn, now, agent, user)
            node = placed["node_id"] if placed else self._worker_for(conn, user)
            return self._route_node(conn, now, node)

    def own_agent(self, user: int, node: str, incarnation: str, agent: str) -> None:
        with self._transaction() as (conn, now):
            self._own_agent(conn, now, user, node, incarnation, agent)

    def _own_agent(
        self, conn: Any, now: int, user: int, node: str, incarnation: str, agent: str
    ) -> int:
        placed = self._placement(conn, now, agent, user)
        if placed is None:
            return self._own_user(conn, now, user, node, incarnation)
        self._node(conn, now, node, incarnation, ready=True)
        if placed["node_id"] != node:
            raise ExecutionConflict("runtime_owner_mismatch")
        return int(placed["version"])

    def route(self, user: int | None) -> str | None:
        with self.db.connect() as conn:
            node = self._worker_for(conn, user)
            return self._route_node(conn, self._now(conn), node)

    def _route_node(self, conn: Any, now: int, node: str | None) -> str | None:
        if node is None:
            return None
        row = conn.execute("SELECT * FROM execution_nodes WHERE node_id=?", (node,)).fetchone()
        origin = self._topology(conn).get(node)
        if not row or not origin or row["role"] != "worker":
            raise ExecutionConflict("executor_fenced")
        self._node(conn, now, node, row["incarnation"], ready=True)
        return origin

    def own_user(self, user: int, node: str, incarnation: str) -> None:
        with self._transaction() as (conn, now):
            self._own_user(conn, now, user, node, incarnation)

    def _own_user(self, conn: Any, now: int, user: int, node: str, incarnation: str) -> int:
        self._node(conn, now, node, incarnation, ready=True)
        target = self._worker_for(conn, user)
        if target is not None and target != node:
            raise ExecutionConflict("runtime_owner_mismatch")
        old = conn.execute("SELECT * FROM execution_owners WHERE user_id=?", (user,)).fetchone()
        if old and (old["node_id"], old["incarnation"]) == (node, incarnation):
            return int(old["token"])
        if (
            old
            and not conn.execute(
                "SELECT 1 FROM execution_stops WHERE node_id=? AND incarnation=?",
                (old["node_id"], old["incarnation"]),
            ).fetchone()
        ):
            raise ExecutionConflict("executor_stop_unconfirmed")
        token = int(old["token"]) + 1 if old else 1
        conn.execute(
            "INSERT INTO execution_owners VALUES(?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET "
            "node_id=excluded.node_id,incarnation=excluded.incarnation,token=excluded.token",
            (user, node, incarnation, token),
        )
        return token

    def agent_busy(self, agent: str, *, except_run: str = "", workspace_only: bool = False) -> bool:
        """Check outstanding work, including operations with an unconfirmed outcome."""
        with self.db.connect() as conn:
            if workspace_only:
                # A stopped executor can still owe receipts, but cannot access
                # a replacement sandbox. Leave its session and reservations intact.
                return bool(
                    conn.execute(
                        "SELECT 1 FROM execution_runs r WHERE r.agent_id=? AND r.run_id<>? "
                        "AND r.operation<>'desktop' AND r.state NOT IN ('completed','failed','cancelled') "
                        f"AND NOT {_STOPPED_UNKNOWN} LIMIT 1",
                        (agent, except_run),
                    ).fetchone()
                )
            return bool(
                conn.execute(
                    "SELECT 1 FROM execution_runs WHERE agent_id=? AND run_id<>? AND state NOT IN ('completed','failed','cancelled') "
                    "UNION ALL SELECT 1 FROM company_runtime_tasks t JOIN company_runtime_threads b ON b.thread_id=t.thread_id "
                    "WHERE b.agent_id=? AND t.status IN ('running','cancel_requested','unknown') LIMIT 1",
                    (agent, except_run, agent),
                ).fetchone()
            )

    def record_plugin_report(self, node: str, incarnation: str, report: dict[str, Any]) -> None:
        with self._transaction(notify=False) as (conn, now):
            self._node(conn, now, node, incarnation, ready=True)
            conn.execute(
                "INSERT INTO settings(key, value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (
                    "execution.plugin-report." + node,
                    json.dumps({**report, "incarnation": incarnation, "reported_at": now}),
                ),
            )

    def runtime_revision(self) -> str:
        """Digest small shared configuration tables; secrets never leave the repository."""
        digest = hashlib.sha256()
        with self.db.connect() as conn:
            for table in ("providers", "settings", "connectors", "skill_packages"):
                query = f"SELECT * FROM {table}"
                if table == "settings":
                    query += " WHERE key NOT LIKE 'execution.plugin-report.%' AND key NOT LIKE 'execution.plugin-bootstrap.%' AND key NOT IN ('execution.plugin-bundle','execution.plugin-target')"
                rows = sorted(
                    wire(
                        {
                            key: bytes(value).hex()
                            if isinstance(value, (bytes, memoryview))
                            else value
                            for key, value in dict(row).items()
                        }
                    )
                    for row in conn.execute(query).fetchall()
                )
                digest.update(wire(rows, limit=16 * MAX_PAYLOAD).encode())
        return digest.hexdigest()

    def runtime_ready(self) -> bool:
        with self.db.connect() as conn:
            return bool(
                conn.execute(
                    "SELECT 1 FROM execution_leaders l JOIN execution_nodes n ON n.node_id=l.node_id AND n.incarnation=l.incarnation WHERE l.name='runtime-host' AND n.state='ready' AND n.lease_until>?",
                    (self._now(conn),),
                ).fetchone()
            )

    def node_ready(self, node: str, incarnation: str) -> bool:
        with self.db.connect() as conn:
            try:
                self._node(conn, self._now(conn), node, incarnation, ready=True)
            except ExecutionConflict:
                return False
            return True

    def nodes(self, *, include_pending: bool = False) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            addresses = self._worker_addresses(conn)
            rows = [
                dict(row)
                for row in conn.execute(
                    "SELECT node_id,incarnation,role,state,container_id,lease_until FROM execution_nodes ORDER BY node_id"
                ).fetchall()
            ]
            if include_pending:
                for node in sorted(addresses.keys() - {row["node_id"] for row in rows}):
                    rows.append(
                        {
                            "node_id": node,
                            "role": "worker",
                            "state": "registered",
                            "incarnation": "",
                            "container_id": "",
                            "lease_until": None,
                        }
                    )
            for row in rows:
                row["origin"], row["address"] = addresses.get(row["node_id"], (None, None))
            return rows

    def node_overview(self) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "WITH work AS (SELECT node_id,COUNT(*) AS spaces,COUNT(DISTINCT user_id) AS employees "
                "FROM execution_placements GROUP BY node_id), "
                f"held AS (SELECT r.node_id,r.agent_id,r.state FROM execution_runs r WHERE {EXECUTION_SLOT_SQL}), "
                "active AS (SELECT node_id,COUNT(*) AS total, "
                "COUNT(CASE WHEN state='running' THEN 1 END) AS executing, "
                "COUNT(CASE WHEN state='awaiting_approval' THEN 1 END) AS approvals, "
                "COUNT(CASE WHEN state='cancel_requested' THEN 1 END) AS cancelling, "
                "COUNT(CASE WHEN state='unknown' THEN 1 END) AS unresolved FROM held GROUP BY node_id), "
                "released AS (SELECT r.node_id,COUNT(*) AS total FROM execution_runs r "
                f"WHERE r.operation<>'desktop' AND {_STOPPED_UNKNOWN} GROUP BY r.node_id), "
                "agent_load AS (SELECT node_id,agent_id,COUNT(*) AS total FROM held GROUP BY node_id,agent_id), "
                "pending AS (SELECT p.node_id,COUNT(*) AS total,MIN(r.created_at) AS oldest FROM execution_runs r "
                "JOIN execution_placements p ON p.agent_id=r.agent_id WHERE r.state='queued' GROUP BY p.node_id), "
                "blocked AS (SELECT a.node_id,COUNT(*) AS total FROM agent_load a "
                "JOIN execution_node_capacity c ON c.node_id=a.node_id WHERE a.total>=c.tasks_per_sandbox "
                "AND EXISTS (SELECT 1 FROM execution_runs r JOIN execution_placements p ON r.agent_id=p.agent_id "
                "WHERE r.agent_id=a.agent_id AND p.node_id=a.node_id AND r.state='queued' AND r.operation<>'desktop') "
                "GROUP BY a.node_id), "
                "sandboxes AS (SELECT node_id,COUNT(*) AS total,COALESCE(SUM(memory_bytes),0) AS memory_used "
                "FROM execution_sandboxes GROUP BY node_id) "
                "SELECT n.node_id,n.incarnation,n.role,n.state,n.container_id,n.lease_until,n.updated_at, "
                "COALESCE(c.running_slots,0) AS running_slots,COALESCE(c.sandbox_slots,0) AS sandbox_slots, "
                "COALESCE(c.tasks_per_sandbox,1) AS tasks_per_sandbox, "
                "COALESCE(c.sandbox_memory_bytes,0) AS sandbox_memory_bytes, "
                "COALESCE(active.total,0) AS running_count,COALESCE(sandboxes.total,0) AS sandbox_count, "
                "COALESCE(active.executing,0) AS executing_count,COALESCE(active.approvals,0) AS awaiting_approval_count, "
                "COALESCE(active.cancelling,0) AS cancel_requested_count,COALESCE(active.unresolved,0) AS unknown_held_count, "
                "COALESCE(released.total,0) AS unknown_released_count,COALESCE(blocked.total,0) AS saturated_agent_count, "
                "(SELECT max_running FROM execution_control WHERE id=1) AS cluster_running_limit, "
                "(SELECT COUNT(*) FROM held) AS cluster_running_count, "
                "(SELECT limit_bytes FROM execution_sandbox_budget WHERE id=1) AS cluster_memory_limit_bytes, "
                "CAST(COALESCE(sandboxes.memory_used,0) AS BIGINT) AS sandbox_memory_used_bytes, "
                "COALESCE(c.sandbox_slots,0)*COALESCE(c.sandbox_memory_bytes,0) AS sandbox_memory_limit_bytes, "
                "COALESCE(work.employees,0) AS employee_count,COALESCE(work.spaces,0) AS workspace_count, "
                "COALESCE(pending.total,0) AS queued_count,pending.oldest AS oldest_queued_at "
                "FROM execution_nodes n LEFT JOIN execution_node_capacity c ON c.node_id=n.node_id "
                "LEFT JOIN work ON work.node_id=n.node_id LEFT JOIN pending ON pending.node_id=n.node_id "
                "LEFT JOIN released ON released.node_id=n.node_id LEFT JOIN blocked ON blocked.node_id=n.node_id "
                "LEFT JOIN active ON active.node_id=n.node_id LEFT JOIN sandboxes ON sandboxes.node_id=n.node_id ORDER BY n.node_id"
            ).fetchall()
            policy = self._resource_policy(conn)
            result = [dict(row) for row in rows]
            if conn.execute("SELECT 1 FROM settings WHERE key='execution.dynamic_site'").fetchone():
                now = self._now(conn)
                active = [
                    r
                    for r in result
                    if r["role"] == "worker" and r["state"] == "ready" and r["lease_until"] > now
                ]
                for entry in result:
                    entry["cluster_running_limit"] = sum(r["running_slots"] for r in active)
                    entry["cluster_memory_limit_bytes"] = sum(
                        r["sandbox_memory_limit_bytes"] for r in active
                    )
            addresses = self._worker_addresses(conn)
            for entry in result:
                entry["origin"], entry["address"] = addresses.get(entry["node_id"], (None, None))
            if policy:
                slots = sum(
                    item["sandbox_slots"] * item["tasks_per_sandbox"] for item in policy.values()
                )
                budget = sum(
                    item["sandbox_slots"] * item["sandbox_memory"] for item in policy.values()
                )
                for entry in result:
                    if entry["role"] == "worker":
                        entry["configured_running_slots"] = slots
                        entry["configured_memory_bytes"] = budget
                        limits = policy.get(entry["node_id"])
                        if limits:
                            entry["sandbox_nano_cpus"] = limits["sandbox_nano_cpus"]
                            entry["sandbox_pids_limit"] = limits["sandbox_pids_limit"]
            return result

    def review_node(
        self, node: str, after: str = "", *, workspace_after: str = ""
    ) -> dict[str, Any]:
        with self.db.connect() as conn:
            workspaces = conn.execute(
                "SELECT * FROM execution_placements WHERE node_id=? AND agent_id>? ORDER BY agent_id LIMIT 500",
                (node, workspace_after),
            ).fetchall()
            runs = conn.execute(
                "SELECT r.run_id,r.user_id,r.agent_id,r.state,r.updated_at FROM execution_runs r LEFT JOIN execution_placements p ON r.agent_id=p.agent_id WHERE COALESCE(r.node_id,p.node_id)=? AND r.run_id>? AND r.state NOT IN ('completed','cancelled','failed') ORDER BY r.run_id LIMIT 500",
                (node, after),
            ).fetchall()
            return {
                "workspaces": [dict(row) for row in workspaces],
                "runs": [dict(row) for row in runs],
            }

    def list_runs(
        self, *, state: str = "unknown", after: str = "", limit: int = 100
    ) -> list[dict[str, Any]]:
        if (
            state
            not in TERMINAL
            | {"unknown", "queued", "running", "awaiting_approval", "cancel_requested"}
            or not 1 <= limit <= 500
        ):
            raise ValueError("invalid_execution_page")
        with self.db.connect() as conn:
            return [
                dict(row)
                for row in conn.execute(
                    "SELECT run_id,user_id,agent_id,thread_id,state,node_id,incarnation,updated_at "
                    "FROM execution_runs WHERE state=? AND run_id>? ORDER BY run_id LIMIT ?",
                    (state, after, limit),
                ).fetchall()
            ]

    def reconciliation(self, run: str) -> dict[str, Any]:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT run_id,user_id,agent_id,thread_id,state,node_id,incarnation,updated_at FROM execution_runs WHERE run_id=?",
                (run,),
            ).fetchone()
            if not row:
                raise ExecutionConflict("execution_not_found")
            models = conn.execute(
                "SELECT reservation_id,provider,reserved,state FROM execution_reservations WHERE run_id=? AND state<>'settled'",
                (run,),
            ).fetchall()
            operations = conn.execute(
                "SELECT operation_id,device_id,generation,state,request_json FROM execution_tools WHERE run_id=? AND state<>'completed'",
                (run,),
            ).fetchall()
            checkpoint = None
            if (
                self.db.dialect == "postgresql"
                and conn.execute("SELECT to_regclass('checkpoints')").fetchone()[0]
            ):
                checkpoint = conn.execute(
                    "SELECT checkpoint_id FROM checkpoints WHERE thread_id=? AND metadata->>'run_id'=? ORDER BY checkpoint_id DESC LIMIT 1",
                    (row["thread_id"], run),
                ).fetchone()
            return {
                "run": dict(row),
                "last_checkpoint": checkpoint[0] if checkpoint else None,
                "models": [dict(item) for item in models],
                "tools": [
                    {
                        **{
                            key: item[key]
                            for key in ("operation_id", "device_id", "generation", "state")
                        },
                        **(json.loads(item["request_json"]) if item["device_id"] == "" else {}),
                    }
                    for item in operations
                ],
            }

    def reconcile(self, run: str, *, outcome: str, evidence: dict[str, Any]) -> None:
        """Operator reconciliation after stop proof; never replay unknown effects."""
        encoded = wire(evidence)
        if (
            outcome not in TERMINAL
            or not isinstance(evidence, dict)
            or not isinstance(evidence.get("reason"), str)
            or len(evidence["reason"].strip()) < 10
            or not isinstance(evidence.get("models", {}), dict)
            or not isinstance(evidence.get("tools", {}), dict)
        ):
            raise ExecutionConflict("reconciliation_evidence_required")
        with self._transaction() as (conn, now):
            row = conn.execute(
                "SELECT r.* FROM execution_runs r JOIN execution_stops s ON s.node_id=r.node_id AND s.incarnation=r.incarnation WHERE r.run_id=?",
                (run,),
            ).fetchone()
            if not row or row["state"] != "unknown":
                raise ExecutionConflict("executor_stop_unconfirmed")
            models = conn.execute(
                "SELECT reservation_id FROM execution_reservations WHERE run_id=? AND state<>'settled'",
                (run,),
            ).fetchall()
            operations = conn.execute(
                "SELECT operation_id FROM execution_tools WHERE run_id=? AND state<>'completed'",
                (run,),
            ).fetchall()
            if set(evidence.get("models", {})) != {item[0] for item in models} or set(
                evidence.get("tools", {})
            ) != {item[0] for item in operations}:
                raise ExecutionConflict("reconciliation_incomplete")
            for key, actual in evidence.get("models", {}).items():
                if type(actual) is not int or actual < 0:
                    raise ExecutionConflict("invalid_token_usage")
                conn.execute(
                    "UPDATE execution_reservations SET state='settled',actual=? WHERE reservation_id=? AND run_id=?",
                    (actual, key, run),
                )
            for key, receipt in evidence.get("tools", {}).items():
                if not isinstance(receipt, dict) or not receipt:
                    raise ExecutionConflict("tool_receipt_required")
                conn.execute(
                    "UPDATE execution_tools SET state='completed',result_json=? WHERE run_id=? AND operation_id=?",
                    (wire(receipt), run, key),
                )
            conn.execute(
                "UPDATE execution_runs SET state=?,updated_at=? WHERE run_id=?", (outcome, now, run)
            )
            conn.execute("DELETE FROM execution_sessions WHERE run_id=?", (run,))
            self._event(
                conn,
                now,
                run,
                "terminal",
                {"type": "execution.state", "state": outcome, "reconciled": True},
            )
            conn.execute(
                "INSERT INTO execution_reconciliations(run_id,evidence,created_at) VALUES(?,?,?)",
                (run, encoded, now),
            )

    def register(
        self,
        node: str,
        incarnation: str,
        role: str,
        *,
        container_id: str = "",
        ttl: int = NODE_LEASE_SECONDS,
        capacity: int = 1,
        sandbox_slots: int = 1,
        tasks_per_sandbox: int = 1,
        sandbox_memory_bytes: int = 256 * 1024**2,
        sandbox_nano_cpus: int = 1_000_000_000,
        sandbox_pids_limit: int = 128,
        dynamic: bool = False,
    ) -> None:
        if (
            not node
            or not incarnation
            or role not in {"web", "worker", "monolith"}
            or not 5 <= ttl <= 300
            or min(capacity, sandbox_slots, tasks_per_sandbox) < 1
            or max(capacity, sandbox_slots, tasks_per_sandbox) > 65536
            or not 6 * 1024**2 <= sandbox_memory_bytes <= 1024**5
            or not 10_000_000 <= sandbox_nano_cpus < 2**63
            or not 1 <= sandbox_pids_limit < 2**63
            or sandbox_slots * tasks_per_sandbox > 65536
        ):
            raise ValueError("invalid_execution_node")
        # The execution capacity is derived from the split Worker settings.
        # Keep accepting the legacy argument so older callers can register,
        # while preventing it from diverging from the durable resource model.
        with self._transaction() as (conn, now):
            policy = self._resource_policy(conn) if role == "worker" else {}
            if dynamic:
                enrollment = self._enrollment(conn, node)
                if role != "worker" or not enrollment:
                    raise ExecutionConflict("worker_identity_conflict")
                policy[node] = enrollment["desired"]["resources"]
            if policy:
                reported = {
                    "sandbox_slots": sandbox_slots,
                    "tasks_per_sandbox": tasks_per_sandbox,
                    "sandbox_memory": sandbox_memory_bytes,
                    "sandbox_nano_cpus": sandbox_nano_cpus,
                    "sandbox_pids_limit": sandbox_pids_limit,
                }
                mismatches = [k for k, v in reported.items() if policy.get(node, {}).get(k) != v]
                if capacity != sandbox_slots * tasks_per_sandbox:
                    mismatches.append("capacity")
                if mismatches:
                    raise ExecutionConflict("worker_resource_mismatch_" + mismatches[0])
            capacity = sandbox_slots * tasks_per_sandbox
            old = conn.execute("SELECT * FROM execution_nodes WHERE node_id=?", (node,)).fetchone()
            if (
                role == "worker"
                and conn.execute(
                    "SELECT 1 FROM settings WHERE key=?", (f"execution.quarantine.{node}",)
                ).fetchone()
            ):
                raise ExecutionConflict("executor_fenced")
            if old and old["incarnation"] == incarnation and old["lease_until"] <= now:
                raise ExecutionConflict("executor_fenced")
            if old and old["incarnation"] == incarnation and not container_id:
                container_id = old["container_id"]
            if old and (
                old["role"] != role
                or (
                    role == "worker"
                    and old["incarnation"] == incarnation
                    and old["container_id"] != container_id
                )
            ):
                raise ExecutionConflict("executor_fenced")
            if conn.execute(
                "SELECT 1 FROM execution_stops WHERE node_id=? AND incarnation=?",
                (node, incarnation),
            ).fetchone():
                raise ExecutionConflict("executor_fenced")
            if (
                old
                and (old["incarnation"] != incarnation or old["state"] != "ready")
                and old["state"] != "stopped"
            ):
                raise ExecutionConflict("executor_stop_unconfirmed")
            other = conn.execute(
                "SELECT 1 FROM execution_nodes WHERE node_id<>? AND state<>'stopped' "
                "AND (role='monolith' OR ?='monolith') LIMIT 1",
                (node, role),
            ).fetchone()
            if other:
                raise ExecutionConflict("execution_mode_conflict")
            if old and old["state"] == "stopped" and old["incarnation"] != incarnation:
                conn.execute(
                    "UPDATE execution_owners SET incarnation=?,token=token+1 WHERE node_id=? AND incarnation=?",
                    (incarnation, node, old["incarnation"]),
                )
                conn.execute(
                    "UPDATE execution_leaders SET incarnation=? WHERE name='runtime-host' AND node_id=? AND incarnation=?",
                    (incarnation, node, old["incarnation"]),
                )
            conn.execute(
                "INSERT INTO execution_nodes(node_id,incarnation,role,state,container_id,lease_until,updated_at) "
                "VALUES(?,?,?,'ready',?,?,?) ON CONFLICT(node_id) DO UPDATE SET "
                "incarnation=excluded.incarnation,role=excluded.role,state='ready',container_id=excluded.container_id,"
                "lease_until=excluded.lease_until,stop_evidence=NULL,updated_at=excluded.updated_at",
                (node, incarnation, role, container_id, now + ttl, now),
            )
            if role == "worker":
                if dynamic and (not old or old["incarnation"] != incarnation):
                    # A newly registered generation cannot accept work until its first heartbeat.
                    conn.execute(
                        "UPDATE execution_nodes SET state='draining' WHERE node_id=?", (node,)
                    )
                    conn.execute(
                        "INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        ("execution.starting." + node, incarnation),
                    )
                conn.execute(
                    "INSERT INTO execution_node_capacity(node_id,running_slots,sandbox_slots,tasks_per_sandbox,sandbox_memory_bytes) VALUES(?,?,?,?,?) "
                    "ON CONFLICT(node_id) DO UPDATE SET running_slots=excluded.running_slots,sandbox_slots=excluded.sandbox_slots,"
                    "tasks_per_sandbox=excluded.tasks_per_sandbox,sandbox_memory_bytes=excluded.sandbox_memory_bytes",
                    (node, capacity, sandbox_slots, tasks_per_sandbox, sandbox_memory_bytes),
                )

    def _node(
        self, conn: Any, now: int, node: str, incarnation: str, *, ready: bool = False
    ) -> Any:
        row = conn.execute("SELECT * FROM execution_nodes WHERE node_id=?", (node,)).fetchone()
        if (
            not row
            or row["incarnation"] != incarnation
            or row["lease_until"] <= now
            or row["state"] not in ({"ready"} if ready else {"ready", "draining"})
        ):
            raise ExecutionConflict("executor_fenced")
        return row

    def heartbeat(self, node: str, incarnation: str, *, ttl: int = NODE_LEASE_SECONDS) -> None:
        if not 5 <= ttl <= 300:
            raise ValueError("invalid_execution_lease")
        with self._transaction() as (conn, now):
            row = self._node(conn, now, node, incarnation)
            if (
                row["state"] == "draining"
                and conn.execute(
                    "DELETE FROM settings WHERE key=? AND value=?",
                    ("execution.starting." + node, incarnation),
                ).rowcount
            ):
                self._activate_worker(conn, node, self._enrollment(conn, node)["desired"])
            conn.execute(
                "UPDATE execution_nodes SET lease_until=?,updated_at=? WHERE node_id=?",
                (now + ttl, now, node),
            )

    def drain(self, node: str, incarnation: str) -> None:
        with self._transaction() as (conn, now):
            self._node(conn, now, node, incarnation)
            conn.execute("DELETE FROM settings WHERE key=?", ("execution.starting." + node,))
            conn.execute(
                "UPDATE execution_nodes SET state='draining',updated_at=? WHERE node_id=?",
                (now, node),
            )

    def node(self, node: str) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM execution_nodes WHERE node_id=?", (node,)).fetchone()
            return dict(row) if row else None

    def reserve_runtime_host(self, node: str, incarnation: str) -> None:
        """Fence legacy singleton services before any scheduler/runtime boots.

        This is deliberately not an expiring scheduler lease. Those services
        still own local containers/checkpoints; a replacement requires stop proof.
        """
        with self._transaction() as (conn, now):
            self._node(conn, now, node, incarnation, ready=True)
            old = conn.execute(
                "SELECT * FROM execution_leaders WHERE name='runtime-host'"
            ).fetchone()
            if old and (old["node_id"], old["incarnation"]) != (node, incarnation):
                previous = conn.execute(
                    "SELECT * FROM execution_nodes WHERE node_id=?", (old["node_id"],)
                ).fetchone()
                if (
                    not previous
                    or previous["incarnation"] != old["incarnation"]
                    or previous["state"] != "stopped"
                ):
                    raise ExecutionConflict("runtime_host_stop_unconfirmed")
            conn.execute(
                "INSERT INTO execution_leaders VALUES('runtime-host',?,?,?) ON CONFLICT(name) DO UPDATE SET node_id=excluded.node_id,incarnation=excluded.incarnation,lease_until=excluded.lease_until",
                (node, incarnation, now),
            )

    def track_workspace(self, node: str, incarnation: str, agent: str, container: str) -> None:
        with self._transaction() as (conn, now):
            self._node(conn, now, node, incarnation)
            row = conn.execute("SELECT user_id FROM agents WHERE agent_id=?", (agent,)).fetchone()
            if row and self._topology(conn):
                self._own_agent(conn, now, int(row[0] or 0), node, incarnation, agent)
            conn.execute(
                "INSERT INTO execution_workspaces VALUES(?,?,?,?) ON CONFLICT(node_id,incarnation,container_id) DO NOTHING",
                (node, incarnation, container, agent),
            )

    def workspaces(self, node: str, incarnation: str) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            return [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM execution_workspaces WHERE node_id=? AND incarnation=?",
                    (node, incarnation),
                ).fetchall()
            ]

    def expire_nodes(self) -> int:
        with self._transaction() as (conn, now):
            rows = conn.execute(
                "SELECT node_id,incarnation FROM execution_nodes WHERE state IN ('ready','draining') AND lease_until<=?",
                (now,),
            ).fetchall()
            for row in rows:
                self._lose_node(conn, now, row["node_id"], row["incarnation"])
            return len(rows)

    def _lose_node(self, conn: Any, now: int, node: str, incarnation: str) -> None:
        conn.execute(
            "UPDATE execution_nodes SET state='suspect',updated_at=? WHERE node_id=? AND incarnation=?",
            (now, node, incarnation),
        )
        runs = conn.execute(
            "SELECT * FROM execution_runs WHERE node_id=? AND incarnation=? AND state IN ('running','cancel_requested','awaiting_approval')",
            (node, incarnation),
        ).fetchall()
        for run in runs:
            attempt = self._attempt_key(node, incarnation, run["token"])
            if (
                run["state"] == "running"
                and conn.execute(
                    "SELECT 1 FROM execution_events WHERE run_id=? AND event_key=? AND NOT EXISTS "
                    "(SELECT 1 FROM execution_events WHERE run_id=? AND event_key=?)",
                    (run["run_id"], attempt, run["run_id"], attempt + ".begun"),
                ).fetchone()
            ):
                conn.execute(
                    "UPDATE execution_runs SET state='queued',node_id=NULL,incarnation=NULL,token=NULL,updated_at=? WHERE run_id=?",
                    (now, run["run_id"]),
                )
                self._event(
                    conn,
                    now,
                    run["run_id"],
                    attempt + ".released",
                    {
                        "type": "execution.state",
                        "state": "queued",
                        "reason": "executor_lost_before_start",
                    },
                )
                continue
            conn.execute(
                "UPDATE execution_runs SET state='unknown',updated_at=? WHERE run_id=?",
                (now, run["run_id"]),
            )
            self._event(
                conn,
                now,
                run["run_id"],
                "executor_lost",
                {
                    "type": "execution.state",
                    "state": "unknown",
                    "failure": {
                        "request_id": execution_request_id(run["request_key"], run["request_json"])
                    },
                },
            )
            conn.execute(
                "UPDATE execution_reservations SET state='unknown' WHERE run_id=? AND state='reserved'",
                (run["run_id"],),
            )
            conn.execute(
                "UPDATE execution_tools SET state='unknown' WHERE run_id=? AND state='sent'",
                (run["run_id"],),
            )
        conn.execute(
            "UPDATE execution_device_connections SET state='disconnected' WHERE node_id=? AND incarnation=?",
            (node, incarnation),
        )

    def record_stop(
        self, node: str, incarnation: str, evidence: dict[str, Any], *, quarantine: bool = False
    ) -> None:
        """Only the infrastructure stop verifier calls this, never a public payload."""
        with self._transaction() as (conn, now):
            row = conn.execute("SELECT * FROM execution_nodes WHERE node_id=?", (node,)).fetchone()
            if (
                not row
                or row["incarnation"] != incarnation
                or evidence.get("container_id") != row["container_id"]
                or not row["container_id"]
                or evidence.get("running") is not False
                or not evidence.get("finished_at")
            ):
                raise ExecutionConflict("executor_stop_unconfirmed")
            has_budget = self._has_sandbox_schema(conn)
            reserved = (
                conn.execute(
                    "SELECT container_name FROM execution_sandboxes WHERE node_id=? AND incarnation=?",
                    (node, incarnation),
                ).fetchall()
                if has_budget
                else []
            )
            if {item[0] for item in reserved} != set(evidence.get("sandboxes", [])):
                raise ExecutionConflict("workspace_stop_unconfirmed")
            if quarantine:
                if row["state"] not in ("suspect", "draining", "stopped"):
                    raise ExecutionConflict("executor_stop_unconfirmed")
                conn.execute(
                    "INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO NOTHING",
                    (f"execution.quarantine.{node}", wire(evidence)),
                )
            self._lose_node(conn, now, node, incarnation)
            if has_budget:
                conn.execute(
                    "DELETE FROM execution_sandboxes WHERE node_id=? AND incarnation=?",
                    (node, incarnation),
                )
                conn.execute(
                    "DELETE FROM settings WHERE key=?", (f"execution.sandbox_pressure.{node}",)
                )
            conn.execute(
                "UPDATE execution_nodes SET state='stopped',stop_evidence=?,updated_at=? WHERE node_id=?",
                (wire(evidence), now, node),
            )
            conn.execute(
                "INSERT INTO execution_stops(node_id,incarnation,evidence,created_at) VALUES(?,?,?,?) ON CONFLICT(node_id,incarnation) DO NOTHING",
                (node, incarnation, wire(evidence), now),
            )

    def _thread(self, conn: Any, user: int, agent: str, thread: str) -> Any:
        row = conn.execute(
            "SELECT t.* FROM threads t JOIN users u ON u.id=t.user_id JOIN agents a ON a.agent_id=t.agent_id "
            "WHERE t.thread_id=? AND t.user_id=? AND t.agent_id=? AND u.disabled=0 AND a.enabled=1",
            (thread, user, agent),
        ).fetchone()
        if not row:
            raise ExecutionConflict("thread_not_owned")
        return row

    def submit(
        self,
        *,
        user: int,
        agent: str,
        thread: str,
        operation: str,
        key: str,
        request: dict[str, Any],
        schedule: tuple[str, str] | None = None,
    ) -> dict[str, Any]:
        if not key or len(key) > 200 or operation not in {"chat", "desktop", "cron", "call"}:
            raise ValueError("invalid_execution_identity")
        encoded = wire(request)
        with self._transaction() as (conn, now):
            thread_row = self._thread(conn, user, agent, thread)
            old = conn.execute(
                "SELECT * FROM execution_runs WHERE user_id=? AND operation=? AND request_key=?",
                (user, operation, key),
            ).fetchone()
            if old:
                if (
                    old["request_json"] != encoded
                    or old["thread_id"] != thread
                    or old["agent_id"] != agent
                ):
                    raise ExecutionConflict("execution_identity_conflict")
                return dict(old)
            if schedule:
                old = conn.execute(
                    "SELECT r.* FROM execution_schedules s JOIN execution_runs r ON r.run_id=s.run_id WHERE s.schedule_id=? AND s.scheduled_at=?",
                    schedule,
                ).fetchone()
                if old:
                    if old["user_id"] != user or old["request_json"] != encoded:
                        raise ExecutionConflict("execution_identity_conflict")
                    return dict(old)
            if conn.execute(
                "SELECT 1 FROM execution_sessions WHERE thread_id=?", (thread,)
            ).fetchone():
                raise ExecutionConflict("thread_already_running")
            if conn.execute(
                "SELECT 1 FROM company_runtime_tasks WHERE thread_id=? AND status IN ('running','cancel_requested','unknown')",
                (thread,),
            ).fetchone():
                raise ExecutionConflict("thread_already_running")
            if (
                thread_row["execution_mode"] == "local"
                or conn.execute(
                    "SELECT 1 FROM company_runtime_threads WHERE thread_id=?", (thread,)
                ).fetchone()
            ):
                raise ExecutionConflict("company_local_thread_read_only_on_server")
            limits = conn.execute("SELECT * FROM execution_control WHERE id=1").fetchone()
            queued = conn.execute(
                "SELECT COUNT(*) FROM execution_runs WHERE state IN ('queued','awaiting_approval')"
            ).fetchone()[0]
            user_queued = conn.execute(
                "SELECT COUNT(*) FROM execution_runs WHERE state IN ('queued','awaiting_approval') AND user_id=?",
                (user,),
            ).fetchone()[0]
            if queued >= limits["max_queued"] or user_queued >= limits["max_user_queued"]:
                raise ExecutionConflict("execution_queue_full")
            run = new_ulid()
            placement = self._placement(conn, now, agent, user) if operation != "desktop" else None
            conn.execute(
                "INSERT INTO execution_runs(run_id,user_id,agent_id,thread_id,operation,request_key,request_json,state,created_at,updated_at) VALUES(?,?,?,?,?,?,?,'queued',?,?)",
                (run, user, agent, thread, operation, key, encoded, now, now),
            )
            if placement:
                conn.execute(
                    "INSERT INTO execution_run_placements VALUES(?,?,?)",
                    (run, placement["instance_id"], placement["version"]),
                )
            conn.execute(
                "INSERT INTO execution_sessions(thread_id,run_id) VALUES(?,?)", (thread, run)
            )
            conn.execute(
                "INSERT INTO execution_fairness(user_id) VALUES(?) ON CONFLICT(user_id) DO NOTHING",
                (user,),
            )
            if schedule:
                conn.execute("INSERT INTO execution_schedules VALUES(?,?,?)", (*schedule, run))
            self._event(conn, now, run, "admitted", {"type": "execution.state", "state": "queued"})
            return dict(
                conn.execute("SELECT * FROM execution_runs WHERE run_id=?", (run,)).fetchone()
            )

    @staticmethod
    def _execution_slot_available(conn: Any, node: str) -> bool:
        """New claims and restored checkpoints share cluster and node admission."""
        row = conn.execute(
            f"WITH held AS (SELECT r.node_id FROM execution_runs r WHERE {EXECUTION_SLOT_SQL}) "
            "SELECT 1 FROM execution_control l LEFT JOIN execution_node_capacity c ON c.node_id=? "
            "WHERE l.id=1 AND (SELECT COUNT(*) FROM held)<l.max_running AND ("
            "NOT EXISTS (SELECT 1 FROM settings WHERE key='execution.placement_cutoff') OR "
            "(SELECT COUNT(*) FROM held WHERE node_id=c.node_id)<c.running_slots)",
            (node,),
        ).fetchone()
        return row is not None

    def _resume_slot_available(self, conn: Any, now: int, node: str, run: str) -> bool:
        if not self._execution_slot_available(conn, node):
            return False
        row = conn.execute(
            f"{_ADMISSION_CTES}SELECT {_SANDBOX_AVAILABLE_SQL} FROM execution_runs r WHERE r.run_id=? AND {_AGENT_SLOT_SQL}",
            (node, node, node, run, node, node),
        ).fetchone()
        if row is None:
            return False
        if not row[0]:
            self._request_reclaim(conn, now, node)
            return False
        return True

    def claim(
        self,
        node: str,
        incarnation: str,
        *,
        run_id: str | None = None,
        eligible_run_ids: tuple[str, ...] | None = None,
        guarded: bool = False,
    ) -> dict[str, Any] | None:
        if eligible_run_ids is not None and not eligible_run_ids:
            return None
        # Unadapted workers must not claim canonical attribution-only work.
        # An adapted worker supplies only IDs with a live process-local caller.
        admission_filter = (
            "AND NOT jsonb_exists(CAST(r.request_json AS jsonb),'canonical_actor') "
            if self.db.dialect == "postgresql"
            else "AND json_type(r.request_json,'$.canonical_actor') IS NULL "
        )
        admission_parameters: tuple[str, ...] = ()
        if eligible_run_ids is not None:
            admission_filter = "AND r.run_id IN (" + ",".join("?" for _ in eligible_run_ids) + ") "
            admission_parameters = eligible_run_ids
        with self._transaction(notify=False) as (conn, now):
            process = self._node(conn, now, node, incarnation, ready=True)
            if process["role"] == "web":
                raise ExecutionConflict("executor_role_invalid")
            if not self._execution_slot_available(conn, node):
                return None
            topology = self._topology(conn)
            nodes = self._employee_topology(conn)
            if topology and node not in topology:
                return None
            index = nodes.index(node) if node in nodes else -1
            runs = conn.execute(
                f"{_ADMISSION_CTES}"
                "SELECT r.*, (r.operation='desktop' OR NOT EXISTS "
                "(SELECT 1 FROM settings WHERE key='execution.placement_cutoff') OR "
                f"{_SANDBOX_AVAILABLE_SQL}) AS sandbox_ready "
                "FROM execution_runs r JOIN execution_fairness f ON f.user_id=r.user_id "
                "JOIN users u ON u.id=r.user_id "
                "LEFT JOIN execution_owners o ON o.user_id=r.user_id "
                "LEFT JOIN execution_nodes n ON n.node_id=o.node_id "
                "LEFT JOIN execution_run_placements b ON b.run_id=r.run_id "
                "LEFT JOIN execution_placements p ON p.instance_id=b.instance_id AND p.agent_id=r.agent_id "
                "WHERE r.state='queued' AND (CAST(? AS TEXT) IS NULL OR r.run_id=?) "
                "AND ((p.node_id=? AND p.state='active' AND p.user_id=r.user_id AND p.version=b.placement_version) OR "
                "(b.run_id IS NULL AND (r.operation='desktop' OR NOT EXISTS (SELECT 1 FROM settings WHERE key='execution.placement_cutoff')) "
                "AND (o.node_id IS NULL OR (o.node_id=? AND o.incarnation=?) OR (n.state='stopped' AND n.incarnation=o.incarnation)) "
                "AND (?=0 OR (u.role='admin' AND ?=0) OR (u.role<>'admin' AND MOD(r.user_id-1,?)=?)))) "
                "AND (r.operation='desktop' OR NOT EXISTS (SELECT 1 FROM settings WHERE key='execution.placement_cutoff') "
                f"OR {_AGENT_SLOT_SQL}) "
                + admission_filter
                + "ORDER BY sandbox_ready DESC,f.last_dispatch,r.created_at,r.run_id LIMIT 32",
                (
                    node,
                    node,
                    node,
                    run_id,
                    run_id,
                    node,
                    node,
                    incarnation,
                    len(nodes),
                    index,
                    max(1, len(nodes)),
                    index,
                    node,
                    node,
                    *admission_parameters,
                ),
            ).fetchall()
            run = None
            if runs and not runs[-1]["sandbox_ready"]:
                self._request_reclaim(conn, now, node)
            for candidate in runs:
                if not candidate["sandbox_ready"]:
                    break
                try:
                    self._thread(
                        conn, candidate["user_id"], candidate["agent_id"], candidate["thread_id"]
                    )
                except ExecutionConflict:
                    conn.execute(
                        "UPDATE execution_runs SET state='failed',updated_at=? WHERE run_id=?",
                        (now, candidate["run_id"]),
                    )
                    conn.execute(
                        "DELETE FROM execution_sessions WHERE run_id=?", (candidate["run_id"],)
                    )
                    self._event(
                        conn,
                        now,
                        candidate["run_id"],
                        "terminal",
                        {
                            "type": "execution.state",
                            "state": "failed",
                            "reason": "thread_not_owned",
                        },
                    )
                    continue
                run = dict(candidate)
                break
            if run is None:
                return None
            binding = conn.execute(
                "SELECT placement_version FROM execution_run_placements WHERE run_id=?",
                (run["run_id"],),
            ).fetchone()
            token = (
                int(binding[0])
                if binding
                else self._own_user(conn, now, run["user_id"], node, incarnation)
            )
            conn.execute(
                "UPDATE execution_runs SET state='running',node_id=?,incarnation=?,token=?,updated_at=? WHERE run_id=?",
                (node, incarnation, token, now, run["run_id"]),
            )
            serial = conn.execute(
                "SELECT COALESCE(MAX(last_dispatch),0)+1 FROM execution_fairness"
            ).fetchone()[0]
            conn.execute(
                "UPDATE execution_fairness SET last_dispatch=? WHERE user_id=?",
                (serial, run["user_id"]),
            )
            self._event(
                conn, now, run["run_id"], "claimed", {"type": "execution.state", "state": "running"}
            )
            result = dict(
                conn.execute(
                    "SELECT * FROM execution_runs WHERE run_id=?", (run["run_id"],)
                ).fetchone()
            )
            if guarded:
                self._event(
                    conn,
                    now,
                    run["run_id"],
                    self._attempt_key(node, incarnation, token),
                    {"type": "execution.claim", "started": False},
                )
                result["guarded_claim"] = True
            return result

    @staticmethod
    def _attempt_key(node: str, incarnation: str, token: int) -> str:
        return "attempt." + hashlib.sha256(wire([node, incarnation, token]).encode()).hexdigest()

    def begin_claim(self, run: str, node: str, incarnation: str, token: int) -> None:
        with self._transaction(notify=False) as (conn, now):
            self._fence(conn, now, run, node, incarnation, token)
            key = self._attempt_key(node, incarnation, token)
            if not conn.execute(
                "SELECT 1 FROM execution_events WHERE run_id=? AND event_key=?", (run, key)
            ).fetchone():
                raise ExecutionConflict("executor_fenced")
            self._event(
                conn, now, run, key + ".begun", {"type": "execution.claim", "started": True}
            )

    def _fence(
        self, conn: Any, now: int, run_id: str, node: str, incarnation: str, token: int
    ) -> Any:
        self._node(conn, now, node, incarnation)
        run = conn.execute(
            "SELECT r.* FROM execution_runs r LEFT JOIN execution_owners o ON o.user_id=r.user_id "
            "LEFT JOIN execution_run_placements b ON b.run_id=r.run_id "
            "LEFT JOIN execution_placements p ON p.agent_id=r.agent_id AND p.instance_id=b.instance_id "
            "WHERE r.run_id=? AND r.node_id=? AND r.incarnation=? AND r.token=? AND "
            "((b.run_id IS NULL AND o.node_id=r.node_id AND o.incarnation=r.incarnation AND o.token=r.token) OR "
            "(p.node_id=r.node_id AND p.user_id=r.user_id AND p.state='active' AND p.version=b.placement_version AND p.version=r.token))",
            (run_id, node, incarnation, token),
        ).fetchone()
        if not run or run["state"] in TERMINAL or run["state"] == "unknown":
            raise ExecutionConflict("executor_fenced")
        return run

    def check(self, run_id: str, node: str, incarnation: str, token: int) -> dict[str, Any]:
        with self.db.connect() as conn:
            run = self._fence(conn, self._now(conn), run_id, node, incarnation, token)
            self._thread(conn, run["user_id"], run["agent_id"], run["thread_id"])
            if run["state"] != "running":
                raise ExecutionConflict("execution_" + run["state"])
            return dict(run)

    def get(self, run_id: str, *, user: int | None = None) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM execution_runs WHERE run_id=?", (run_id,)).fetchone()
            return dict(row) if row and (user is None or row["user_id"] == user) else None

    def active(self, thread: str) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT r.* FROM execution_sessions s JOIN execution_runs r ON r.run_id=s.run_id WHERE s.thread_id=?",
                (thread,),
            ).fetchone()
            return dict(row) if row else None

    def chat_candidates(self, agent: str, thread: str, before: str | None) -> list[dict[str, Any]]:
        """Read a bounded page of original requests; their actors still need checking."""
        with self.db.connect() as conn:
            query = (
                "SELECT run_id, request_json FROM execution_runs "
                "WHERE operation='chat' AND agent_id=? AND thread_id=?"
            )
            args = [agent, thread]
            if before is not None:
                query += " AND run_id<?"
                args.append(before)
            rows = conn.execute(query + " ORDER BY run_id DESC LIMIT 24", args).fetchall()
            return [dict(row) for row in rows]

    def by_request(self, *, user: int, operation: str, key: str) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM execution_runs WHERE user_id=? AND operation=? AND request_key=?",
                (user, operation, key),
            ).fetchone()
            return dict(row) if row else None

    def scheduled(self, schedule: str, at: str) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT r.* FROM execution_schedules s JOIN execution_runs r ON r.run_id=s.run_id WHERE s.schedule_id=? AND s.scheduled_at=?",
                (schedule, at),
            ).fetchone()
            return dict(row) if row else None

    def _event(self, conn: Any, now: int, run: str, key: str, payload: dict[str, Any]) -> int:
        encoded = wire(payload, limit=256 * 1024)
        old = conn.execute(
            "SELECT seq,payload FROM execution_events WHERE run_id=? AND event_key=?", (run, key)
        ).fetchone()
        if old:
            if old["payload"] != encoded:
                raise ExecutionConflict("event_identity_conflict")
            return int(old["seq"])
        row = conn.execute(
            "UPDATE execution_runs SET event_seq=event_seq+1 WHERE run_id=? RETURNING event_seq",
            (run,),
        ).fetchone()
        seq = int(row[0])
        conn.execute(
            "INSERT INTO execution_events VALUES(?,?,?,?,?)", (run, seq, key, encoded, now)
        )
        conn.execute(
            "INSERT INTO execution_outbox(run_id,seq,created_at) VALUES(?,?,?)", (run, seq, now)
        )
        return seq

    def append(
        self,
        run: str,
        node: str,
        incarnation: str,
        token: int,
        *,
        key: str,
        payload: dict[str, Any],
    ) -> int:
        if key.startswith("attempt."):
            raise ExecutionConflict("event_identity_conflict")
        with self._transaction() as (conn, now):
            self._fence(conn, now, run, node, incarnation, token)
            return self._event(conn, now, run, key, payload)

    def events(
        self, run: str, *, user: int, after: int = 0, limit: int = 100
    ) -> list[dict[str, Any]]:
        if after < 0 or not 1 <= limit <= 500:
            raise ValueError("invalid_event_page")
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT e.* FROM execution_events e JOIN execution_runs r ON r.run_id=e.run_id WHERE e.run_id=? AND r.user_id=? AND e.seq>? ORDER BY e.seq LIMIT ?",
                (run, user, after, limit),
            ).fetchall()
            return [{**dict(row), "payload": json.loads(row["payload"])} for row in rows]

    def cancel_user(self, user: int) -> None:
        """Persist policy-change cancellation for every worker owning this user's runs."""
        with self.db.connect() as conn:
            runs = conn.execute(
                "SELECT run_id FROM execution_runs WHERE user_id=? AND operation<>'desktop' "
                "AND state IN ('queued','running','awaiting_approval','cancel_requested')",
                (user,),
            ).fetchall()
        for row in runs:
            try:
                self.command(
                    row["run_id"],
                    user=user,
                    key="employee-resources-changed",
                    kind="cancel",
                    payload={},
                )
            except ExecutionConflict as exc:
                # A worker may finish between the read and the cancellation.
                if str(exc) != "execution_not_active":
                    raise

    def command(
        self, run: str, *, user: int, key: str, kind: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        if not key or len(key) > 200 or kind not in {"cancel", "approval"}:
            raise ValueError("invalid_execution_command")
        encoded = wire(payload, limit=64 * 1024)
        with self._transaction() as (conn, now):
            row = conn.execute(
                "SELECT * FROM execution_runs WHERE run_id=? AND user_id=?", (run, user)
            ).fetchone()
            if not row:
                raise ExecutionConflict("execution_not_found")
            self._thread(conn, user, row["agent_id"], row["thread_id"])
            old = conn.execute(
                "SELECT * FROM execution_commands WHERE run_id=? AND command_key=?", (run, key)
            ).fetchone()
            if old:
                if old["payload"] != encoded or old["kind"] != kind:
                    raise ExecutionConflict("command_identity_conflict")
                return dict(old)
            if row["state"] in TERMINAL or row["state"] == "unknown":
                raise ExecutionConflict("execution_not_active")
            if kind == "cancel" and row["state"] == "cancel_requested":
                pending = conn.execute(
                    "SELECT * FROM execution_commands WHERE run_id=? AND kind='cancel' ORDER BY created_at LIMIT 1",
                    (run,),
                ).fetchone()
                if pending:
                    return dict(pending)
            state = "pending"
            if kind == "approval":
                if (
                    row["state"] != "awaiting_approval"
                    or payload.get("approval_id") != row["approval_id"]
                ):
                    raise ExecutionConflict("approval_not_pending")
                if conn.execute(
                    "SELECT 1 FROM execution_commands WHERE run_id=? AND kind='approval' AND payload=?",
                    (run, encoded),
                ).fetchone():
                    raise ExecutionConflict("approval_already_decided")
                # Clear the pending ID atomically; another command cannot decide it again.
                conn.execute("UPDATE execution_runs SET approval_id=NULL WHERE run_id=?", (run,))
            if kind == "cancel":
                if row["state"] == "queued":
                    conn.execute(
                        "UPDATE execution_runs SET state='cancelled',updated_at=? WHERE run_id=?",
                        (now, run),
                    )
                    conn.execute("DELETE FROM execution_sessions WHERE run_id=?", (run,))
                    state = "applied"
                else:
                    conn.execute(
                        "UPDATE execution_runs SET state='cancel_requested',updated_at=? WHERE run_id=?",
                        (now, run),
                    )
            conn.execute(
                "INSERT INTO execution_commands VALUES(?,?,?,?,?,?)",
                (run, key, kind, encoded, state, now),
            )
            self._event(
                conn,
                now,
                run,
                "command:" + key,
                {"type": "execution.command", "kind": kind, "key": key, "state": state},
            )
            if kind == "cancel" and state == "applied":
                self._event(
                    conn, now, run, "terminal", {"type": "execution.state", "state": "cancelled"}
                )
            return dict(
                conn.execute(
                    "SELECT * FROM execution_commands WHERE run_id=? AND command_key=?", (run, key)
                ).fetchone()
            )

    def commands(self, run: str, node: str, incarnation: str, token: int) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            self._fence(conn, self._now(conn), run, node, incarnation, token)
            rows = conn.execute(
                "SELECT * FROM execution_commands WHERE run_id=? AND state='pending' ORDER BY created_at,command_key LIMIT 100",
                (run,),
            ).fetchall()
            return [{**dict(row), "payload": json.loads(row["payload"])} for row in rows]

    def applied(self, run: str, node: str, incarnation: str, token: int, key: str) -> None:
        with self._transaction() as (conn, now):
            row = self._fence(conn, now, run, node, incarnation, token)
            command = conn.execute(
                "SELECT * FROM execution_commands WHERE run_id=? AND command_key=?", (run, key)
            ).fetchone()
            if not command:
                raise ExecutionConflict("command_not_found")
            if command["state"] == "applied":
                return
            if command["kind"] == "approval":
                if row["state"] != "awaiting_approval":
                    raise ExecutionConflict("approval_not_pending")
                # Pausing for approval never released this run's slot.
                conn.execute(
                    "UPDATE execution_runs SET state='running',updated_at=? WHERE run_id=?",
                    (now, run),
                )
            conn.execute(
                "UPDATE execution_commands SET state='applied' WHERE run_id=? AND command_key=?",
                (run, key),
            )

    def transition(
        self,
        run: str,
        node: str,
        incarnation: str,
        token: int,
        state: str,
        *,
        approval_id: str | None = None,
        final_frames: list[dict[str, Any]] | None = None,
        failure: dict[str, str] | None = None,
    ) -> None:
        if state not in TERMINAL | {"awaiting_approval", "unknown"} or (
            state == "awaiting_approval" and not approval_id
        ):
            raise ValueError("invalid_execution_transition")
        with self._transaction() as (conn, now):
            row = self._fence(conn, now, run, node, incarnation, token)
            if row["state"] == "cancel_requested" and state not in {
                "cancelled",
                "failed",
                "unknown",
            }:
                raise ExecutionConflict("execution_cancel_requested")
            conn.execute(
                "UPDATE execution_runs SET state=?,approval_id=?,updated_at=? WHERE run_id=?",
                (state, approval_id, now, run),
            )
            self._event(
                conn,
                now,
                run,
                "terminal" if state in TERMINAL else f"state:{state}:{approval_id or ''}",
                {
                    "type": "execution.state",
                    "state": state,
                    "approval_id": approval_id,
                    "frames": final_frames or [],
                    **({"failure": failure} if failure else {}),
                },
            )
            if state in TERMINAL:
                pending = conn.execute(
                    "SELECT 1 FROM execution_tools WHERE run_id=? AND state IN ('sent','unknown') LIMIT 1",
                    (run,),
                ).fetchone()
                if pending:
                    raise ExecutionConflict("tool_result_unconfirmed")
                if conn.execute(
                    "SELECT 1 FROM execution_reservations WHERE run_id=? AND state<>'settled' LIMIT 1",
                    (run,),
                ).fetchone():
                    raise ExecutionConflict("model_result_unconfirmed")
                conn.execute("DELETE FROM execution_sessions WHERE run_id=?", (run,))
            elif state == "unknown":
                conn.execute(
                    "UPDATE execution_reservations SET state='unknown' WHERE run_id=? AND state='reserved'",
                    (run,),
                )
                conn.execute(
                    "UPDATE execution_tools SET state='unknown' WHERE run_id=? AND state='sent'",
                    (run,),
                )

    def reserve_model(
        self,
        run: str,
        node: str,
        incarnation: str,
        token: int,
        *,
        key: str,
        provider: str,
        tokens: int,
        quota_remaining: int | None,
    ) -> None:
        if tokens < 1:
            raise ValueError("invalid_token_reservation")
        with self._transaction() as (conn, now):
            row = self._fence(conn, now, run, node, incarnation, token)
            if row["state"] != "running":
                raise ExecutionConflict("execution_not_running")
            old = conn.execute(
                "SELECT * FROM execution_reservations WHERE reservation_id=?", (key,)
            ).fetchone()
            if old:
                # A duplicate is never permission to send the model request again.
                raise ExecutionConflict("model_request_already_reserved")
            limit = conn.execute("SELECT max_models FROM execution_control WHERE id=1").fetchone()[
                0
            ]
            if limit > 0:
                count = conn.execute(
                    "SELECT COUNT(*) FROM execution_reservations WHERE state IN ('reserved','unknown')"
                ).fetchone()[0]
                if count >= limit:
                    raise ExecutionConflict("model_capacity_exceeded")
            policy = conn.execute(
                "SELECT value FROM user_policies WHERE user_id=? AND name='token_quota' AND enabled=1",
                (row["user_id"],),
            ).fetchone()
            if policy:
                try:
                    quota = int(policy["value"])
                except (TypeError, ValueError):
                    raise ExecutionConflict("token_quota_invalid") from None
                used = conn.execute(
                    "SELECT COALESCE(SUM(total_tokens),0) FROM usage_log l WHERE user_id=? AND (execution_run_id IS NULL OR NOT EXISTS(SELECT 1 FROM execution_runs r WHERE r.run_id=l.execution_run_id))",
                    (row["user_id"],),
                ).fetchone()[0]
                charged = conn.execute(
                    "SELECT COALESCE(SUM(CASE WHEN COALESCE(s.total,0)>COALESCE(l.total,0) THEN s.total ELSE COALESCE(l.total,0) END),0) "
                    "FROM execution_runs r LEFT JOIN (SELECT run_id,SUM(actual) total FROM execution_reservations WHERE state='settled' GROUP BY run_id) s ON s.run_id=r.run_id "
                    "LEFT JOIN (SELECT execution_run_id,SUM(total_tokens) total FROM usage_log WHERE execution_run_id IS NOT NULL GROUP BY execution_run_id) l ON l.execution_run_id=r.run_id WHERE r.user_id=?",
                    (row["user_id"],),
                ).fetchone()[0]
                remaining = max(
                    0, quota - used - charged - enterprise_token_total(conn, row["user_id"])
                )
                quota_remaining = (
                    remaining if quota_remaining is None else min(quota_remaining, remaining)
                )
            held = conn.execute(
                "SELECT COALESCE(SUM(s.reserved),0) FROM execution_reservations s JOIN execution_runs r ON r.run_id=s.run_id WHERE r.user_id=? AND s.state IN ('reserved','unknown')",
                (row["user_id"],),
            ).fetchone()[0]
            if quota_remaining is not None and held + tokens > quota_remaining:
                raise ExecutionConflict("token_quota_exceeded")
            conn.execute(
                "INSERT INTO execution_reservations VALUES(?,?,?,?,NULL,'reserved',?)",
                (key, run, provider, tokens, now),
            )

    def proxy_run(
        self, *, task: str, user: int, device: str, node: str, incarnation: str
    ) -> dict[str, Any]:
        """Join a desktop model request to global admission without stealing its lease."""
        with self._transaction() as (conn, now):
            self._node(conn, now, node, incarnation, ready=True)
            if self._topology(conn):
                self._own_user(conn, now, user, node, incarnation)
            remote = conn.execute(
                "SELECT t.thread_id,b.agent_id FROM company_runtime_tasks t JOIN company_runtime_threads b ON b.thread_id=t.thread_id WHERE t.task_id=? AND t.device_id=? AND b.owner_user_id=? AND t.status='running'",
                (task, device, user),
            ).fetchone()
            if not remote:
                raise ExecutionConflict("desktop_task_not_active")
            self._thread(conn, user, remote["agent_id"], remote["thread_id"])
            control = conn.execute("SELECT * FROM execution_control WHERE id=1").fetchone()
            if control["max_models"] > 0:
                # These are waiting requests, not active provider calls. Without
                # an explicit model limit there is no model-admission queue.
                pending = conn.execute(
                    "SELECT COUNT(*),COALESCE(SUM(CASE WHEN user_id=? THEN 1 ELSE 0 END),0) "
                    "FROM execution_runs r WHERE operation='desktop' AND state='running' "
                    "AND NOT EXISTS (SELECT 1 FROM execution_reservations s WHERE s.run_id=r.run_id)",
                    (user,),
                ).fetchone()
                if pending[0] >= control["max_queued"] or pending[1] >= control["max_user_queued"]:
                    raise ExecutionConflict("execution_queue_full")
            owner = conn.execute(
                "SELECT o.*,n.state FROM execution_owners o JOIN execution_nodes n ON n.node_id=o.node_id AND n.incarnation=o.incarnation WHERE o.user_id=?",
                (user,),
            ).fetchone()
            token = int(owner["token"]) if owner else 0
            if (
                owner
                and (owner["node_id"], owner["incarnation"]) != (node, incarnation)
                and owner["state"] != "stopped"
            ):
                raise ExecutionConflict("executor_stop_unconfirmed")
            if not owner or (owner["node_id"], owner["incarnation"]) != (node, incarnation):
                token += 1
                conn.execute(
                    "INSERT INTO execution_owners VALUES(?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET node_id=excluded.node_id,incarnation=excluded.incarnation,token=excluded.token",
                    (user, node, incarnation, token),
                )
            run = new_ulid()
            conn.execute(
                "INSERT INTO execution_runs(run_id,user_id,agent_id,thread_id,operation,request_key,request_json,state,node_id,incarnation,token,created_at,updated_at) VALUES(?,?,?,?,'desktop',?,?,'running',?,?,?,?,?)",
                (
                    run,
                    user,
                    remote["agent_id"],
                    remote["thread_id"],
                    run,
                    wire({"task_id": task}),
                    node,
                    incarnation,
                    token,
                    now,
                    now,
                ),
            )
            return dict(
                conn.execute("SELECT * FROM execution_runs WHERE run_id=?", (run,)).fetchone()
            )

    def settle_model(
        self, run: str, node: str, incarnation: str, token: int, *, key: str, actual: int | None
    ) -> None:
        if actual is not None and actual < 0:
            raise ValueError("invalid_token_usage")
        with self._transaction() as (conn, now):
            self._fence(conn, now, run, node, incarnation, token)
            row = conn.execute(
                "SELECT * FROM execution_reservations WHERE reservation_id=? AND run_id=?",
                (key, run),
            ).fetchone()
            if not row:
                raise ExecutionConflict("reservation_not_found")
            state = "unknown" if actual is None else "settled"
            if row["state"] == "settled":
                if row["actual"] != actual:
                    raise ExecutionConflict("reservation_identity_conflict")
                return
            conn.execute(
                "UPDATE execution_reservations SET state=?,actual=? WHERE reservation_id=?",
                (state, actual, key),
            )

    def leader(self, name: str, node: str, incarnation: str, *, ttl: int = 15) -> bool:
        if not 5 <= ttl <= 60:
            raise ValueError("invalid_leader_lease")
        with self._transaction() as (conn, now):
            self._node(conn, now, node, incarnation, ready=True)
            old = conn.execute("SELECT * FROM execution_leaders WHERE name=?", (name,)).fetchone()
            if (
                old
                and old["lease_until"] > now
                and (old["node_id"], old["incarnation"]) != (node, incarnation)
            ):
                return False
            conn.execute(
                "INSERT INTO execution_leaders VALUES(?,?,?,?) ON CONFLICT(name) DO UPDATE SET node_id=excluded.node_id,incarnation=excluded.incarnation,lease_until=excluded.lease_until",
                (name, node, incarnation, now + ttl),
            )
            return True

    def connect_device(
        self, device: str, *, user: int, node: str, incarnation: str, metadata: dict[str, Any]
    ) -> int:
        encoded = wire(metadata, limit=64 * 1024)
        with self._transaction() as (conn, now):
            self._node(conn, now, node, incarnation, ready=True)
            if self._topology(conn):
                self._own_user(conn, now, user, node, incarnation)
            identity = conn.execute(
                "SELECT owner_user_id,revoked_at,expires_at FROM desktop_devices WHERE device_id=?",
                (device,),
            ).fetchone()
            if (
                not identity
                or identity["owner_user_id"] != user
                or identity["revoked_at"]
                or identity["expires_at"] <= now
            ):
                raise ExecutionConflict("device_credentials_invalid")
            old = conn.execute(
                "SELECT generation FROM execution_device_connections WHERE device_id=?", (device,)
            ).fetchone()
            generation = int(old["generation"]) + 1 if old else 1
            conn.execute(
                "UPDATE execution_tools SET state='unknown' WHERE device_id=? AND state IN ('pending','sent')",
                (device,),
            )
            conn.execute(
                "INSERT INTO execution_device_connections VALUES(?,?,?,?,?,'connected',?) ON CONFLICT(device_id) DO UPDATE SET user_id=excluded.user_id,node_id=excluded.node_id,incarnation=excluded.incarnation,generation=excluded.generation,state='connected',metadata=excluded.metadata",
                (device, user, node, incarnation, generation, encoded),
            )
            return generation

    def disconnect_device(self, device: str, node: str, incarnation: str, generation: int) -> None:
        with self._transaction() as (conn, _):
            changed = conn.execute(
                "UPDATE execution_device_connections SET state='disconnected' WHERE device_id=? AND node_id=? AND incarnation=? AND generation=?",
                (device, node, incarnation, generation),
            ).rowcount
            if changed:
                conn.execute(
                    "UPDATE execution_tools SET state='unknown' WHERE device_id=? AND generation=? AND state IN ('pending','sent')",
                    (device, generation),
                )

    def device(self, device: str, *, user: int) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT d.* FROM execution_device_connections d JOIN execution_nodes n ON n.node_id=d.node_id AND n.incarnation=d.incarnation JOIN desktop_devices i ON i.device_id=d.device_id WHERE d.device_id=? AND d.user_id=? AND d.state='connected' AND n.state IN ('ready','draining') AND n.lease_until>? AND i.revoked_at IS NULL AND i.expires_at>?",
                (device, user, self._now(conn), self._now(conn)),
            ).fetchone()
            return {**dict(row), "metadata": json.loads(row["metadata"])} if row else None

    def tool(self, run: str, operation: str) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM execution_tools WHERE run_id=? AND operation_id=?", (run, operation)
            ).fetchone()
            return dict(row) if row else None

    def start_harness_tool(
        self,
        run: str,
        node: str,
        incarnation: str,
        token: int,
        operation: str,
        name: str,
        arguments_sha256: str,
    ) -> None:
        with self._transaction() as (conn, now):
            owner = self._fence(conn, now, run, node, incarnation, token)
            if owner["state"] != "running":
                raise ExecutionConflict("execution_not_running")
            inserted = conn.execute(
                "INSERT INTO execution_tools(run_id,operation_id,device_id,generation,request_json,state) "
                "VALUES(?,?,'',0,?,'sent') ON CONFLICT(run_id,operation_id) DO NOTHING",
                (run, operation, wire({"tool_name": name, "arguments_sha256": arguments_sha256})),
            )
            if inserted.rowcount != 1:
                raise ExecutionConflict("tool_result_unconfirmed")

    def finish_harness_tool(
        self,
        run: str,
        node: str,
        incarnation: str,
        token: int,
        operation: str,
    ) -> None:
        with self._transaction() as (conn, now):
            self._fence(conn, now, run, node, incarnation, token)
            updated = conn.execute(
                "UPDATE execution_tools SET state='completed',result_json=? "
                "WHERE run_id=? AND operation_id=? AND device_id='' AND state='sent'",
                (wire({"returned": True}), run, operation),
            )
            if updated.rowcount != 1:
                raise ExecutionConflict("tool_result_unconfirmed")

    def request_tool(
        self,
        run: str,
        node: str,
        incarnation: str,
        token: int,
        *,
        operation: str,
        device: str,
        generation: int,
        request: dict[str, Any],
    ) -> dict[str, Any]:
        encoded = wire(request)
        with self._transaction() as (conn, now):
            owner = self._fence(conn, now, run, node, incarnation, token)
            if owner["state"] != "running":
                raise ExecutionConflict("execution_not_running")
            connection = conn.execute(
                "SELECT * FROM execution_device_connections WHERE device_id=? AND generation=? AND user_id=? AND state='connected'",
                (device, generation, owner["user_id"]),
            ).fetchone()
            if not connection:
                raise ExecutionConflict("device_connection_changed")
            self._node(conn, now, connection["node_id"], connection["incarnation"])
            identity = conn.execute(
                "SELECT * FROM desktop_devices WHERE device_id=? AND revoked_at IS NULL AND expires_at>?",
                (device, now),
            ).fetchone()
            if not identity:
                raise ExecutionConflict("device_credentials_invalid")
            old = conn.execute(
                "SELECT * FROM execution_tools WHERE run_id=? AND operation_id=?", (run, operation)
            ).fetchone()
            if old:
                if (old["request_json"], old["device_id"], old["generation"]) != (
                    encoded,
                    device,
                    generation,
                ):
                    raise ExecutionConflict("tool_identity_conflict")
                return dict(old)
            conn.execute(
                "INSERT INTO execution_tools VALUES(?,?,?,?,?,'pending',NULL)",
                (run, operation, device, generation, encoded),
            )
            return dict(
                conn.execute(
                    "SELECT * FROM execution_tools WHERE run_id=? AND operation_id=?",
                    (run, operation),
                ).fetchone()
            )

    def take_tools(
        self, device: str, node: str, incarnation: str, generation: int
    ) -> list[dict[str, Any]]:
        with self._transaction() as (conn, now):
            self._node(conn, now, node, incarnation)
            connection = conn.execute(
                "SELECT 1 FROM execution_device_connections WHERE device_id=? AND node_id=? AND incarnation=? AND generation=? AND state='connected'",
                (device, node, incarnation, generation),
            ).fetchone()
            if not connection:
                raise ExecutionConflict("device_connection_changed")
            rows = conn.execute(
                "SELECT t.* FROM execution_tools t JOIN execution_runs r ON r.run_id=t.run_id JOIN execution_nodes n ON n.node_id=r.node_id AND n.incarnation=r.incarnation WHERE t.device_id=? AND t.generation=? AND t.state='pending' AND r.state='running' AND n.state IN ('ready','draining') AND n.lease_until>? ORDER BY t.operation_id LIMIT 16",
                (device, generation, now),
            ).fetchall()
            for row in rows:
                conn.execute(
                    "UPDATE execution_tools SET state='sent' WHERE run_id=? AND operation_id=?",
                    (row["run_id"], row["operation_id"]),
                )
            return [{**dict(row), "request": json.loads(row["request_json"])} for row in rows]

    def send_tool(
        self, run: str, operation: str, *, device: str, node: str, incarnation: str, generation: int
    ) -> None:
        """Claim one socket delivery, persisting uncertainty before sending bytes."""
        with self._transaction() as (conn, now):
            self._node(conn, now, node, incarnation)
            connection = conn.execute(
                "SELECT 1 FROM execution_device_connections WHERE device_id=? AND node_id=? AND incarnation=? AND generation=? AND state='connected'",
                (device, node, incarnation, generation),
            ).fetchone()
            owner = conn.execute("SELECT * FROM execution_runs WHERE run_id=?", (run,)).fetchone()
            if not connection or not owner or owner["state"] != "running":
                raise ExecutionConflict("device_connection_changed")
            self._fence(conn, now, run, owner["node_id"], owner["incarnation"], owner["token"])
            if not conn.execute(
                "UPDATE execution_tools SET state='sent' WHERE run_id=? AND operation_id=? AND device_id=? AND generation=? AND state='pending'",
                (run, operation, device, generation),
            ).rowcount:
                raise ExecutionConflict("tool_already_sent")

    def device_operation(
        self, device: str, generation: int, operation: str
    ) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM execution_tools WHERE device_id=? AND generation=? AND operation_id=? LIMIT 2",
                (device, generation, operation),
            ).fetchall()
            return dict(rows[0]) if len(rows) == 1 else None

    def complete_tool(
        self,
        run: str,
        operation: str,
        *,
        device: str,
        node: str,
        incarnation: str,
        generation: int,
        result: dict[str, Any],
    ) -> None:
        encoded = wire(result)
        with self._transaction() as (conn, now):
            self._node(conn, now, node, incarnation)
            connection = conn.execute(
                "SELECT 1 FROM execution_device_connections WHERE device_id=? AND node_id=? AND incarnation=? AND generation=? AND state='connected'",
                (device, node, incarnation, generation),
            ).fetchone()
            row = conn.execute(
                "SELECT * FROM execution_tools WHERE run_id=? AND operation_id=? AND device_id=? AND generation=?",
                (run, operation, device, generation),
            ).fetchone()
            if not connection or not row or row["state"] not in {"sent", "unknown", "completed"}:
                raise ExecutionConflict("device_connection_changed")
            if row["state"] == "completed":
                if row["result_json"] != encoded:
                    raise ExecutionConflict("tool_identity_conflict")
                return
            conn.execute(
                "UPDATE execution_tools SET state='completed',result_json=? WHERE run_id=? AND operation_id=?",
                (encoded, run, operation),
            )
            self._event(
                conn,
                now,
                run,
                "tool:" + operation,
                {"type": "execution.tool", "operation_id": operation, "state": "completed"},
            )
