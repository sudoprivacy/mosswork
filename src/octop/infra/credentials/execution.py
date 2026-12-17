"""Server-owned, invocation-local credential authorization."""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.utils.asyncio import offload


@dataclass(frozen=True)
class SkillCall:
    user: int
    agent: str
    scope: str
    slug: str
    requirement: str
    digest: str


@dataclass
class CronAuthorization:
    cron_id: str
    agent: str
    user: int
    binding_ids: tuple[str, ...]
    repo: Any
    failure: ErrorCode | None = None

    async def check(self) -> None:
        row = await offload(self.repo.get, self.cron_id)
        if (
            not row
            or row.agent_id != self.agent
            or row.user_id != self.user
            or not set(self.binding_ids).issubset(row.credential_binding_ids)
        ):
            self.failure = ErrorCode.CREDENTIAL_BINDING_INVALID
            raise MossworkError.localized(self.failure)

    async def validate(self, services: Any) -> None:
        await self.check()
        from octop.infra.db.repos._base import now_ts

        for key in self.binding_ids:
            row = await offload(services.credential_binding_repo.get, key)
            if (
                not row
                or row.agent_id != self.agent
                or row.user_id != self.user
                or row.scope_key
                or row.consumer_type not in ("agent_skill", "cron_job")
                or (row.consumer_type == "cron_job" and row.consumer_id != self.cron_id)
            ):
                self.failure = ErrorCode.CREDENTIAL_BINDING_INVALID
            elif row.status == "needs_review":
                self.failure = ErrorCode.CREDENTIAL_REQUIREMENT_CHANGED
            elif row.status != "active":
                self.failure = ErrorCode.CREDENTIAL_REVOKED
            else:
                credential = await offload(services.credential_repo.get_by_db_id, row.credential_id)
                if not credential or credential.status != "active":
                    self.failure = ErrorCode.CREDENTIAL_REVOKED
                elif credential.expires_at is not None and credential.expires_at <= now_ts():
                    self.failure = ErrorCode.CREDENTIAL_EXPIRED
            if self.failure:
                raise MossworkError.localized(self.failure)


skill_call: ContextVar[SkillCall | None] = ContextVar("credential_skill_call", default=None)
cron_authorization: ContextVar[CronAuthorization | None] = ContextVar(
    "credential_cron", default=None
)
