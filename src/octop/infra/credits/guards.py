"""Runtime isolation and per-account stream slots for credit-billed users."""

from __future__ import annotations

import os
import uuid
from typing import Any

from octop.infra.agents.settings.tool_catalog import BUILTIN_TOOL_CATALOG
from octop.infra.backend.isolation import host_mcp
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
from octop.infra.users.capabilities import CAPABILITIES
from octop.infra.utils.asyncio import offload
from octop.infra.voice.presets import VOICE_ENABLED_KEY

EXTERNAL_EVENT_ROLE = "external_event_user"

# Pure conversation tools. They do not touch the control-plane filesystem or shell.
_CONVERSATION_TOOLS = frozenset({"ask_user_question", "current_time", "write_todos"})

WORKSPACE_TOOLS = frozenset(
    entry.name for entry in BUILTIN_TOOL_CATALOG if entry.category == "filesystem"
) | {"delete", "virtual_to_native_path"}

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
_PLUGIN_CAPABILITIES = {
    "web_search": "web_search",
    "image_generation": "image",
    "video_generation": "video",
    "text_to_speech": "tts",
    "speech_to_text": "asr",
}
_EVENT_TOOL_MODULES = {
    "search_knowledge": "knowledge_bases",
    "company_connector_call": "connectors",
    "load_company_skill": "skill_packages",
}
_DESKTOP_TOOL_PERMISSIONS = {
    **_EVENT_TOOL_MODULES,
    **{item[4]: item[0] for item in CAPABILITIES.values()},
}


def max_concurrent_streams() -> int:
    raw = os.environ.get("MOSSWORK_CREDIT_MAX_CONCURRENT_STREAMS", "3")
    try:
        value = int(raw)
    except ValueError:
        return 3
    return min(3, max(2, value))


def chat_tool_permissions(conn: Any, user_id: int) -> tuple[bool, set[str]]:
    """Resolve the same role inheritance as UserRow for a running conversation."""
    from octop.infra.db.repos.user_roles import parse_string_list

    row = conn.execute(
        "SELECT u.role, CASE WHEN u.promo_registered=1 OR u.role=? THEN r.permissions "
        "ELSE CAST(u.permissions AS TEXT) END AS permissions FROM users u "
        "LEFT JOIN user_role r ON r.user_role_id=u.role WHERE u.id=? AND u.disabled=0",
        (EXTERNAL_EVENT_ROLE, user_id),
    ).fetchone()
    if row is None:
        raise MossworkError.localized(ErrorCode.FORBIDDEN)
    if row["role"] == "admin":
        from octop.infra.users.permissions import PERMISSIONS

        return True, set(PERMISSIONS)
    return False, set(parse_string_list(row["permissions"]))


def chat_module_permissions(conn: Any, user_id: int) -> set[str]:
    return chat_tool_permissions(conn, user_id)[1]


def external_event_http_denied(
    role: str,
    path: str,
    method: str = "GET",
    *,
    promo_registered: bool = False,
    permissions: tuple[str, ...] = (),
) -> bool:
    if role == "admin":
        return False
    if (role == EXTERNAL_EVENT_ROLE or promo_registered) and path.rstrip("/") in {
        "/api/providers/resolved",
        "/api/providers/active-model",
    }:
        return method.upper() not in {"GET", "HEAD"}
    parts = path.rstrip("/").split("/")
    module = parts[2] if len(parts) > 2 else ""
    resource = parts[4] if module == "agents" and len(parts) > 4 else ""

    if module in {"filesystem", "workspace"}:
        return "storage_backends" not in permissions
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


def visible_event_tools(
    db: DatabasePool, user_id: int, tools: Any, *, granted: set[str] | None = None
) -> list[Any]:
    """Filter the tools offered by the desktop worker using current company grants."""
    if not isinstance(tools, list):
        return []
    capabilities = desktop_capabilities(db, user_id, granted=granted)
    visible = []
    for tool in tools:
        names = _tool_names([tool])
        if not names or names[0] not in DESKTOP_LOCAL_TOOLS or host_mcp(tool):
            continue
        permission = _DESKTOP_TOOL_PERMISSIONS.get(names[0])
        if permission is None or capabilities.get(permission):
            visible.append(tool)
    return visible


def plugin_is_open(conn: Any, plugin: str, now: int) -> bool:
    ref = plugin if plugin.startswith(PLUGIN_PREFIX) else f"{PLUGIN_PREFIX}{plugin}"
    pricing = lookup_pricing(conn, ref, now)
    return pricing is not None and plugin_unit_micro(pricing) > 0


def desktop_capabilities(
    db: DatabasePool, user_id: int, *, granted: set[str] | None = None
) -> dict[str, bool]:
    """Resolve role modules, assigned company services, and paid plugin availability."""
    with db.connect() as conn:
        modules = chat_module_permissions(conn, user_id)
        price_required = is_external_event_user(conn, user_id)
        voice_disabled = conn.execute(
            "SELECT 1 FROM settings WHERE key=? AND value='0'", (VOICE_ENABLED_KEY,)
        ).fetchone()
        now = now_ts()
        return (
            {module: module in modules for module in _EVENT_TOOL_MODULES.values()}
            | {"terminal": "terminal" in modules}
            | {
                item[0]: (granted is None or identity in granted)
                and (not voice_disabled or item[0] not in {"speech_to_text", "text_to_speech"})
                and (not price_required or plugin_is_open(conn, _PLUGIN_CAPABILITIES[item[0]], now))
                for identity, item in CAPABILITIES.items()
            }
        )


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
    required_module = {
        "skills": "skill_packages",
        "connector": "connectors",
        "knowledge": "knowledge_bases",
    }.get(capability)
    if capability == "server_tool" or required_module:
        with db.connect() as conn:
            admin, modules = chat_tool_permissions(conn, user_id)
            if admin or required_module in modules:
                return
        raise MossworkError(
            ErrorCode.FORBIDDEN,
            "server tool denied",
            details={
                "reason": "server_tool_denied",
                "cause": "permission",
                "capability": capability,
            },
        )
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
        model_ref=pricing.model_ref,
        amount=amount,
        turn_key=turn_key,
        pricing_id=pricing.id,
        pricing_snapshot=pricing.snapshot(),
        estimated_cost=estimated,
        max_slots=max_concurrent_streams(),
    )
