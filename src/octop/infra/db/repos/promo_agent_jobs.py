"""Default assistant creation requested by a committed voucher claim."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos._base import now_ts
from octop.infra.utils.ulid import new_ulid

LEASE_SECONDS = 120


@dataclass(frozen=True)
class PromoAgentJob:
    user_id: int
    agent_id: str
    attempt: int


class PromoAgentJobRepo:
    def __init__(self, db: DatabasePool):
        self._db = db

    @staticmethod
    def enqueue(conn: Any, user_id: int, now: int) -> None:
        conn.execute(
            "INSERT INTO promo_agent_jobs(user_id,agent_id,available_at) "
            "SELECT id,?,? FROM users WHERE id=? AND disabled=0 "
            "AND (role='admin' OR expert_access_mode!='assigned_only') "
            "AND NOT EXISTS (SELECT 1 FROM agents WHERE user_id=users.id AND enabled=1) "
            "ON CONFLICT(user_id) DO NOTHING",
            (new_ulid(), now, user_id),
        )

    def pending_agent(self, user_id: int) -> str | None:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT agent_id FROM promo_agent_jobs WHERE user_id=?", (user_id,)
            ).fetchone()
        return str(row[0]) if row else None

    def reserved_agents(self) -> set[str]:
        with self._db.connect() as conn:
            return {str(row[0]) for row in conn.execute("SELECT agent_id FROM promo_agent_jobs")}

    def take(self, owns_user: Callable[[int], bool] | None = None) -> PromoAgentJob | None:
        now = now_ts()
        sql = "SELECT user_id FROM promo_agent_jobs WHERE available_at<=? ORDER BY available_at,user_id"
        with self._db.connect() as conn:
            candidates = conn.execute(sql if owns_user else sql + " LIMIT 1", (now,)).fetchall()
        for candidate in candidates:
            user_id = int(candidate[0])
            if owns_user is not None and not owns_user(user_id):
                continue
            with self._db.transaction() as conn:
                row = conn.execute(
                    "UPDATE promo_agent_jobs SET available_at=?,attempt=attempt+1 "
                    "WHERE user_id=? AND available_at<=? RETURNING agent_id,attempt",
                    (now + LEASE_SECONDS, user_id, now),
                ).fetchone()
            if row:
                return PromoAgentJob(user_id, str(row[0]), int(row[1]))
        return None

    def renew(self, job: PromoAgentJob) -> bool:
        with self._db.transaction() as conn:
            result = conn.execute(
                "UPDATE promo_agent_jobs SET available_at=? WHERE user_id=? AND agent_id=? AND attempt=?",
                (now_ts() + LEASE_SECONDS, job.user_id, job.agent_id, job.attempt),
            )
        return bool(result.rowcount)

    def finish(self, job: PromoAgentJob, *, retry: bool = False) -> None:
        # A stalled process must not acknowledge a later attempt or a new claim's job.
        where = "WHERE user_id=? AND agent_id=? AND attempt=?"
        key = (job.user_id, job.agent_id, job.attempt)
        with self._db.transaction() as conn:
            if retry:
                next_attempt = now_ts() + min(300, 2 ** min(job.attempt, 9))
                conn.execute(
                    "UPDATE promo_agent_jobs SET available_at=? " + where, (next_attempt, *key)
                )
            else:
                conn.execute("DELETE FROM promo_agent_jobs " + where, key)
