"""Session wire checks shared by standard and managed ACP clients."""

from __future__ import annotations

from typing import Any, TypeGuard

from moss_harness.acp.runtime_status import supports_engine_observation

MEMORY_METHOD = "_sudocode/session/memory"
MEMORY_CAPABILITY = "memoryManagement"
HOST_CONTEXT_METHOD = "_sudocode/session/host_context"


def host_context_meta() -> dict[str, Any]:
    return {"sudocode": {"hostContext": {"version": 1}}}


def supports_host_context(result: dict[str, Any]) -> bool:
    return supports_engine_observation(result.get("_meta"), "hostContext")


def supports_session_load(result: object) -> TypeGuard[dict[str, Any]]:
    if not isinstance(result, dict) or type(result.get("protocolVersion")) is not int:
        return False
    capabilities = result.get("agentCapabilities")
    return (
        result["protocolVersion"] == 1
        and isinstance(capabilities, dict)
        and capabilities.get("loadSession") is True
    )


def supports_session_close(result: dict[str, Any]) -> bool:
    capabilities = result.get("agentCapabilities")
    session = capabilities.get("sessionCapabilities") if isinstance(capabilities, dict) else None
    return isinstance(session, dict) and isinstance(session.get("close"), dict)


def matches_session(result: object, session_id: str) -> bool:
    # The ACP load result may omit an ID. Any returned identifiers must agree.
    return isinstance(result, dict) and all(
        result[key] == session_id for key in ("sessionId", "session_id", "id") if key in result
    )


def text_prompt(session_id: str, text: str) -> dict[str, Any]:
    return {"sessionId": session_id, "prompt": [{"type": "text", "text": text}]}
