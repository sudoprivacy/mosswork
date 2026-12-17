"""Current canonical access to existing, owned Product dashboard chats."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from octop.infra.db.repos.retained_cohost import RetainedSessionUnavailable
from octop.infra.db.repos.retained_session_projection import SessionProjectionUnavailable
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.identity.canonical import has_signed_scope
from octop.infra.native_host.context import HostSelection
from octop.infra.users.expert_access import ExpertAccess

if TYPE_CHECKING:
    from octop.infra.agents.execution_backend import ChatOperation
    from octop.infra.db.repos.retained_cohost import RetainedCohostBinding
    from octop.infra.db.services import RepoBundle
    from octop.infra.execution.selection import ProductCohostSelections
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


class OwnedManagedChatAuthority:
    """Current dashboard admission for one member's retained managed Expert."""

    def __init__(self, repos: RepoBundle, selections: ProductCohostSelections) -> None:
        self._threads = repos.thread_repo
        self._access = ExpertAccess(repos)
        self._selections = selections

    async def __call__(
        self,
        agent_id: str,
        thread_id: str,
        *,
        admission: CanonicalAuthenticatedRequest,
        operation: ChatOperation,
    ) -> None:
        await self.resolve(HostSelection(agent_id, thread_id), admission, operation)

    async def resolve(
        self,
        selection: HostSelection,
        admission: CanonicalAuthenticatedRequest,
        operation: ChatOperation,
    ) -> RetainedCohostBinding:
        """Resolve the original only after checking scope, entitlement and Product grant."""
        if operation not in {"submit", "observe", "cancel"}:
            raise MossworkError.localized(ErrorCode.FORBIDDEN, status=403)
        identity = await admission.revalidate()
        actor = identity.snapshot
        if not actor.moss_access.is_enabled or not has_signed_scope(
            actor.scopes, "sessions:attach"
        ):
            raise MossworkError.localized(ErrorCode.FORBIDDEN, status=403)
        user_id = identity.projection.local_user_id

        def check_product_access() -> None:
            enabled = self._threads.managed_dashboard_agent_enabled(
                user_id=user_id, agent_id=selection.agent_id, thread_id=selection.thread_id
            )
            if enabled is None or (not enabled and operation == "submit"):
                raise MossworkError.localized(ErrorCode.FORBIDDEN, status=403)
            self._access.assert_use(user_id, selection.agent_id)

        # Verify local ownership before reading another store's native binding.
        await asyncio.to_thread(check_product_access)
        try:
            original = await self._selections.current(actor, selection)
        except (PermissionError, RetainedSessionUnavailable, SessionProjectionUnavailable):
            raise MossworkError.localized(ErrorCode.FORBIDDEN, status=403) from None
        if original.owner_id != actor.member.owner_id:
            raise MossworkError.localized(ErrorCode.FORBIDDEN, status=403)
        await asyncio.to_thread(check_product_access)
        await admission.revalidate()
        return original
