"""Runtime isolation and per-account stream slots for credit-billed users."""

from __future__ import annotations

import os
import uuid
from typing import Any

from octop.infra.agents.settings.tool_catalog import BUILTIN_TOOL_CATALOG
from octop.infra.backend.isolation import HOST_TOOLS, host_mcp
from octop.infra.credits.billing import (
    PLUGIN_PREFIX,
    credit_billing_enabled,
    lookup_pricing,
    plugin_unit_micro,
)
from octop.infra.credits.holds import place_hold, quote_model_hold
from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos._base import now_ts
from octop.infra.db.repos.credit_usage import is_external_event_user as is_external_event_user
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.utils.asyncio import offload

EXTERNAL_EVENT_ROLE = "external_event_user"

# Pure conversation tools. They do not touch the control-plane filesystem or shell.
_CONVERSATION_TOOLS = frozenset({"ask_user_question", "current_time", "write_todos"})

# Host shell names. These are never the sandbox workspace tool (that name is execute).
_HOST_SHELL_ALIASES = frozenset({"shell", "bash", "terminal"})

# Names accepted by the desktop receipt protocol; some proxy to company services.
DESKTOP_LOCAL_TOOLS = frozenset(
    {
        "execute",
        "ls",
        "read_file",
        "write_file",
        "edit_file",
        "glob",
        "grep",
        "write_todos",
        "current_time",
        "memory_search",
        "memory_get",
        "remember",
        "search_knowledge",
        "company_generate_image",
        "company_generate_video",
        "company_synthesize_speech",
        "company_transcribe_audio",
        "company_web_search",
        "send_local_file",
        "load_company_skill",
        "company_connector_call",
    }
)
_PLUGIN_TOOLS = {
    "company_web_search": "web_search",
    "company_generate_image": "image",
    "company_generate_video": "video",
    "company_synthesize_speech": "tts",
    "company_transcribe_audio": "asr",
}
_COMPANY_TOOLS = frozenset(
    {
        "memory_search",
        "memory_get",
        "remember",
        "search_knowledge",
        "company_connector_call",
        "load_company_skill",
    }
)
_EVENT_TOOL_MODULES = {
    "search_knowledge": "knowledge_bases",
    "company_connector_call": "connectors",
    "load_company_skill": "skill_packages",
}


def max_concurrent_streams() -> int:
    raw = os.environ.get("MOSSWORK_CREDIT_MAX_CONCURRENT_STREAMS", "3")
    try:
        value = int(raw)
    except ValueError:
        return 3
    return min(3, max(2, value))


_CHAT_MODULES = frozenset(_EVENT_TOOL_MODULES.values())


def chat_module_permissions(conn: Any, user_id: int) -> set[str]:
    """Resolve the same role inheritance as UserRow for a running conversation."""
    from octop.infra.db.repos.user_roles import parse_string_list

    row = conn.execute(
        "SELECT u.role, CASE WHEN u.promo_registered=1 OR u.role=? THEN r.permissions "
        "ELSE CAST(u.permissions AS TEXT) END AS permissions FROM users u "
        "LEFT JOIN user_role r ON r.user_role_id=u.role WHERE u.id=? AND u.disabled=0",
        (EXTERNAL_EVENT_ROLE, user_id),
    ).fetchone()
    if row is None:
        return set()
    if row["role"] == "admin":
        return set(_CHAT_MODULES)
    return set(_CHAT_MODULES).intersection(parse_string_list(row["permissions"]))


def external_event_http_denied(
    role: str,
    path: str,
    method: str = "GET",
    *,
    promo_registered: bool = False,
    permissions: tuple[str, ...] = (),
) -> bool:
    if role != EXTERNAL_EVENT_ROLE and not promo_registered:
        return False
    if path.rstrip("/") in {"/api/providers/resolved", "/api/providers/active-model"}:
        return method.upper() not in {"GET", "HEAD"}
    parts = path.rstrip("/").split("/")
    module = parts[2] if len(parts) > 2 else ""
    resource = parts[4] if module == "agents" and len(parts) > 4 else ""

    # Direct host access and auxiliary calls without wallet settlement are
    # separate from the module configuration pages.
    if module == "voice" and parts[3:] in (["stt"], ["tts"]):
        return True
    if resource == "chat" and parts[5:] == ["polish"]:
        return True
    if module in {"filesystem", "workspace"}:
        return "storage_backends" not in permissions
    if resource == "workspace" and parts[5:] != ["download"]:
        return "terminal" not in permissions
    if resource == "threads" and parts[6:7] == ["workspace"]:
        return "terminal" not in permissions
    if resource in {"settings", "acp"}:
        return "terminal" not in permissions
    return False


def _tool_names(tools: Any) -> list[str]:
    if not isinstance(tools, list):
        return []
    names: list[str] = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        function = tool.get("function")
        raw = tool.get("name")
        if raw is None and isinstance(function, dict):
            raw = function.get("name")
        if isinstance(raw, str) and raw.strip():
            names.append(raw.strip())
    return names


def is_event_tool_allowed(name: str) -> bool:
    """Only exact, non-executing conversation builtins run on the server."""
    return name in _CONVERSATION_TOOLS


def is_server_tool(name: str) -> bool:
    """True when an external event account must not run this tool."""
    return not is_event_tool_allowed(name)


def event_registration_denylist() -> frozenset[str]:
    """Builtin names to hide when an external event account's tools are registered."""
    denied = {
        entry.name
        for entry in BUILTIN_TOOL_CATALOG
        if not is_event_tool_allowed(entry.name)
        and entry.name not in {"search_knowledge", "read_file"}
    }
    return frozenset(denied | HOST_TOOLS | _HOST_SHELL_ALIASES)


def visible_event_tools(db: DatabasePool, user_id: int, tools: Any) -> list[Any]:
    """Filter the catalog the desktop client asked the model to see.

    External event accounts keep desktop-local tools (they run on the client)
    and conversation tools. Host tools and host stdio MCP stay off the catalog.
    Other roles keep the original list. This does not authorize server execution.
    """
    if not isinstance(tools, list):
        return []
    with db.connect() as conn:
        external = is_external_event_user(conn, user_id)
        modules = chat_module_permissions(conn, user_id)
        paid = {
            name
            for name, plugin in _PLUGIN_TOOLS.items()
            if external and plugin_is_open(conn, plugin, now_ts())
        }
    if not external:
        return [
            tool for tool in tools if _EVENT_TOOL_MODULES.get(_tool_label(tool)) in {None, *modules}
        ]
    visible: list[Any] = []
    for tool in tools:
        if host_mcp(tool):
            continue
        label = _tool_label(tool)
        if (label in _COMPANY_TOOLS and _EVENT_TOOL_MODULES.get(label) not in modules) or (
            label in _PLUGIN_TOOLS and label not in paid
        ):
            continue
        if label in HOST_TOOLS or label in _HOST_SHELL_ALIASES:
            continue
        if label in DESKTOP_LOCAL_TOOLS or is_event_tool_allowed(label):
            visible.append(tool)
    return visible


def _tool_label(tool: Any) -> str:
    if isinstance(tool, dict):
        names = _tool_names([tool])
        return names[0] if names else ""
    return str(getattr(tool, "name", "") or "")


def assert_server_tools(db: DatabasePool, user_id: int, tools: Any) -> None:
    names = _tool_names(tools)
    if not names:
        return
    with db.connect() as conn:
        if not is_external_event_user(conn, user_id):
            return
    denied = [name for name in names if is_server_tool(name)]
    if denied:
        raise MossworkError(
            ErrorCode.FORBIDDEN,
            "server tool denied",
            details={"reason": "server_tool_denied", "tools": denied},
        )


def plugin_is_open(conn: Any, plugin: str, now: int) -> bool:
    ref = plugin if plugin.startswith(PLUGIN_PREFIX) else f"{PLUGIN_PREFIX}{plugin}"
    pricing = lookup_pricing(conn, ref, now)
    return pricing is not None and plugin_unit_micro(pricing) > 0


def event_runtime_policy(
    db: DatabasePool, user: int, capabilities: dict[str, bool]
) -> tuple[bool, dict[str, bool]]:
    plugins = {
        "image_generation": "image",
        "video_generation": "video",
        "speech_to_text": "asr",
        "text_to_speech": "tts",
        "web_search": "web_search",
    }
    with db.connect() as conn:
        modules = chat_module_permissions(conn, user)
        module_flags = {key: key in modules for key in _CHAT_MODULES}
        if not is_external_event_user(conn, user):
            return False, {**capabilities, **module_flags}
        return True, {
            name: enabled and name in plugins and plugin_is_open(conn, plugins[name], now_ts())
            for name, enabled in capabilities.items()
        } | module_flags


def assert_plugin_allowed(db: DatabasePool, user_id: int, plugin: str) -> None:
    """External event users cannot call non-token plugins until a per-call price exists."""
    with db.connect() as conn:
        if not is_external_event_user(conn, user_id):
            return
        if plugin_is_open(conn, plugin, now_ts()):
            return
    raise MossworkError(
        ErrorCode.FORBIDDEN,
        "plugin disabled",
        details={"reason": "plugin_disabled", "plugin": plugin},
    )


def assert_runtime_capability(db: DatabasePool, user_id: int, capability: str) -> None:
    if capability in {"server_tool", "knowledge", "connector", "memory", "skills"}:
        with db.connect() as conn:
            external = is_external_event_user(conn, user_id)
            module = {
                "knowledge": "knowledge_bases",
                "connector": "connectors",
                "skills": "skill_packages",
            }.get(capability)
            if module and module in chat_module_permissions(conn, user_id):
                return
        if module or external:
            raise MossworkError(
                ErrorCode.FORBIDDEN,
                "server tool denied",
                details={"reason": "server_tool_denied", "capability": capability},
            )
        return
    if capability in {"web_search", "image", "video", "voice", "asr", "tts"}:
        assert_plugin_allowed(db, user_id, capability)


async def guard_company_capability(svc: Any, capability: str) -> None:
    await offload(assert_runtime_capability, svc.services.db, svc.owner, capability)


def begin_billed_stream(
    db: DatabasePool,
    user_id: int,
    model_ref: str | None,
    turn_key: str | None = None,
    *,
    prompt_tokens: int = 0,
    max_output_tokens: int = 0,
    request_id: str | None = None,
) -> int | None:
    """Reserve one model call. Returns the hold id, or None when billing is off."""
    with db.connect() as conn:
        if not credit_billing_enabled(conn, user_id):
            return None
        pricing = (
            lookup_pricing(conn, model_ref, now_ts())
            if model_ref and not model_ref.startswith(PLUGIN_PREFIX)
            else None
        )
    if pricing is None:
        raise MossworkError(ErrorCode.MODEL_PRICING_MISSING, "model pricing missing")
    from octop.infra.credits.billing import _cost_micro

    amount = quote_model_hold(pricing, prompt_tokens, max_output_tokens)
    estimated = _cost_micro(
        pricing=pricing,
        uncached_input_tokens=max(0, int(prompt_tokens * 1.1)),
        cache_read_tokens=0,
        cache_write_tokens=0,
        output_tokens=max(0, max_output_tokens),
    )
    return place_hold(
        db,
        user_id=user_id,
        request_id=request_id or uuid.uuid4().hex,
        kind="model",
        model_ref=model_ref or "unknown",
        amount=amount,
        turn_key=turn_key,
        pricing_id=pricing.id,
        pricing_snapshot=pricing.snapshot(),
        estimated_cost=estimated,
        max_slots=max_concurrent_streams(),
    )
