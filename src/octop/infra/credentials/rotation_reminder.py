"""Daily owner notifications for credentials past their rotation interval."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from pydantic import ValidationError

from octop.infra.credentials.models import RotationPolicy
from octop.infra.db.repos._base import now_ts
from octop.infra.utils.asyncio import offload

if TYPE_CHECKING:
    from octop.infra.cron.manager import CronManager
    from octop.infra.db.repos.credentials import CredentialRow, CredentialTemplateRow
    from octop.infra.db.services import RepoBundle
    from octop.infra.gateway.gateway import Gateway


def due_basis(row: CredentialRow, template: CredentialTemplateRow | None, now: int) -> int | None:
    """Return the start of the due cycle, independent of automatic token refresh."""
    if not template or template.status != "active" or row.status != "active":
        return None
    if not template.rotation_policy_json:
        return None
    try:
        days = RotationPolicy.model_validate_json(template.rotation_policy_json).remind_after_days
    except ValidationError:
        return None
    basis = row.manual_rotated_at or row.created_at
    if days and days > 0 and now - basis >= days * 86400:
        return basis
    return None


class RotationReminderService:
    def __init__(self, get_repos: Callable[[], RepoBundle | None], gateway: Gateway) -> None:
        self._get_repos = get_repos
        self._gateway = gateway

    def install(self, cron_manager: CronManager) -> None:
        cron_manager.schedule_system_job(
            "credential_rotation_reminder", trigger="cron:0 3 * * *", func=self.scan_and_notify
        )

    @staticmethod
    def _pending(repos: RepoBundle) -> list[tuple[CredentialRow, int]]:
        now = now_ts()
        templates = {t.template_id: t for t in repos.credential_template_repo.list()}
        reminded = repos.rotation_reminder_repo.list_reminders()
        pending = []
        for row in repos.credential_repo.list_admin():
            basis = due_basis(row, templates.get(row.template_id), now)
            if basis is not None and reminded.get(row.credential_id) != basis:
                pending.append((row, basis))
        return pending

    async def scan_and_notify(self) -> None:
        # The setup wizard can replace the database after this job was registered.
        repos = self._get_repos()
        if repos is None:
            return
        for row, basis in await offload(self._pending, repos):
            if repos is not self._get_repos():
                return
            sent = await self._gateway.notify_credential_reminder(
                row.owner_user_id, row.credential_id, row.display_name
            )
            if repos is not self._get_repos():
                return
            if sent:
                await offload(repos.rotation_reminder_repo.upsert, row.credential_id, basis)
