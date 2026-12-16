"""Current canonical access to existing, owned Product dashboard chats."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.identity.canonical import has_signed_scope
from octop.infra.users.expert_access import ExpertAccess

if TYPE_CHECKING:
    from octop.infra.agents.execution_backend import ChatOperation
    from octop.infra.db.services import RepoBundle
    from octop.infra.identity.request_principal import CanonicalAuthenticatedRequest


class DashboardChatAuthority:
    def __init__(self, repos: RepoBundle) -> None:
        self._threads = repos.thread_repo
        self._access = ExpertAccess(repos)

    async def __call__(
        self,
        agent_id: str,
        thread_id: str,
        *,
        admission: CanonicalAuthenticatedRequest,
        operation: ChatOperation,
    ) -> None:
        # AgentManager brackets this assertion with current canonical verification.
        identity = admission.identity
        if not has_signed_scope(identity.snapshot.scopes, "sessions:attach"):
            raise MossworkError.localized(ErrorCode.FORBIDDEN, status=403)
        user_id = identity.projection.local_user_id

        def check_product_access() -> None:
            enabled = self._threads.local_dashboard_agent_enabled(
                user_id=user_id, agent_id=agent_id, thread_id=thread_id
            )
            if enabled is None or (not enabled and operation == "submit"):
                raise MossworkError.localized(ErrorCode.FORBIDDEN, status=403)
            self._access.assert_use(user_id, agent_id)

        await asyncio.to_thread(check_product_access)
