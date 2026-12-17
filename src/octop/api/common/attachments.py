"""Chat attachment HTTP helpers — thin wrappers over :mod:`inbound_store`."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from octop.api.common.agent import agent_is_shared, require_agent_row
from octop.api.common.workspace import require_private_workspace
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.gateway.media.attachment_hints import is_preview_media_type
from octop.infra.gateway.media.inbound_store import (
    InboundFile,
    chat_attachment_filename,
    write_inbound,
)
from octop.infra.users.expert_access import ExpertAccess
from octop.infra.users.permissions import user_has_permission
from octop.infra.utils.asyncio import offload

if TYPE_CHECKING:
    from moss_harness.backends.workspace import BackendWorkspace


@dataclass(frozen=True)
class StoredAttachment:
    filename: str
    media_type: str
    size: int
    data_path: str
    owner_id: int = 0


def _stored_from_inbound(inbound: InboundFile, *, owner_id: int = 0) -> StoredAttachment:
    return StoredAttachment(
        owner_id=owner_id,
        filename=inbound.filename,
        media_type=inbound.media_type,
        size=inbound.size,
        data_path=inbound.path,
    )


def dashboard_inbound_preview_url(
    agent_id: str,
    workspace_path: str,
    *,
    media_type: str = "",
) -> str:
    """JWT-protected preview/download URL for dashboard UI (not for LLM)."""
    rel = workspace_path.lstrip("/")
    aid = quote(agent_id, safe="")
    if is_preview_media_type(media_type):
        params = f"source={quote(rel, safe='')}"
        if media_type:
            params += f"&mime_type={quote(media_type, safe='')}"
        return f"/api/agents/{aid}/media/preview?{params}"
    return f"/api/agents/{aid}/workspace/download?path={quote(rel, safe='')}"


async def chat_attachment_scope(
    server: Any, user: Any, agent_id: str, as_user: int | None
) -> int | None:
    row = require_agent_row(agent_id, user=user, as_user=as_user, server=server)
    await offload(ExpertAccess(server.services).assert_use, as_user or user.id, agent_id)
    return (as_user or user.id) if agent_is_shared(row) else None


async def check_attachment_read(
    server: Any, user: Any, agent_id: str, path: str, as_user: int | None
) -> bool:
    """Return true for an attachment checked against the caller's inbound directory."""
    if user.is_admin and as_user is None:
        return False
    shared_owner = await chat_attachment_scope(server, user, agent_id, as_user)
    directory = "inbound" if shared_owner is None else f"inbound/{shared_owner}"
    filename = chat_attachment_filename(path, directory)
    if filename is None:
        if shared_owner is None and user_has_permission(user, "terminal"):
            workspace = await offload(
                server.app_runtime.agent_registry.workspace_for_agent, agent_id
            )
            require_private_workspace(workspace)
            return False
        raise MossworkError.localized(ErrorCode.FORBIDDEN)
    workspace = await offload(server.app_runtime.agent_registry.workspace_for_agent, agent_id)
    if workspace is None:
        raise MossworkError.localized(ErrorCode.AGENT_NOT_FOUND)
    try:
        await offload(workspace.check_subdirectory, directory, filename)
    except PermissionError as exc:
        raise MossworkError.localized(ErrorCode.FORBIDDEN) from exc
    return True


async def save_attachment(
    workspace: BackendWorkspace,
    *,
    owner_id: int,
    filename: str,
    media_type: str,
    data: bytes,
    max_bytes: int | None = None,
    shared_owner: int | None = None,
) -> StoredAttachment:
    del owner_id  # access control is JWT + agent scope at download time
    inbound = await write_inbound(
        workspace,
        data,
        filename=filename,
        media_type=media_type,
        max_bytes=max_bytes,
        shared_owner=shared_owner,
    )
    return _stored_from_inbound(inbound)
