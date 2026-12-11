"""Built-in LangChain tool exposing the brokered HTTP path to skills."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from langchain_core.tools import StructuredTool
from langgraph.config import get_config

if TYPE_CHECKING:
    from octop.infra.credentials.broker import CredentialBroker

_CREDENTIAL_HTTP_DESC = (
    "Call an external service using a credential bound to this agent. "
    "When using an installed skill, pass its directory slug as skill and its declared requirement id as binding_alias. "
    "The platform will prompt privately for missing credentials. Without a skill, "
    "binding_alias must be one of the aliases configured on this agent's "
    "credential bindings — never guess. method/path/query must stay within the "
    "template policy; anything outside is rejected before any network call. "
    "Returns the response text, or 'Error: ...' when denied."
)


def _tool_ctx() -> tuple[str, int]:
    cfg = get_config().get("configurable") or {}
    agent_id = cfg.get("agent_id")
    user_raw = cfg.get("user")
    if not agent_id or user_raw is None:
        raise ValueError("missing configurable agent identity")
    return str(agent_id), int(user_raw)


def build_credential_http_tools(broker: CredentialBroker) -> list[StructuredTool]:
    async def credential_http(
        binding_alias: str,
        method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"],
        path: str,
        query: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
        skill: str | None = None,
    ) -> str:
        ctx_agent, ctx_user = _tool_ctx()
        return await broker.execute(
            agent_id=ctx_agent,
            user_id=ctx_user,
            binding_alias=binding_alias,
            method=method,
            path=path,
            query=query,
            body=body,
            **({"skill": skill} if skill else {}),
        )

    return [
        StructuredTool.from_function(
            coroutine=credential_http,
            name="credential_http",
            description=_CREDENTIAL_HTTP_DESC,
        )
    ]
