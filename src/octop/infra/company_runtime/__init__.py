"""Company-authoritative services for the desktop mosswork execution runtime."""

PROTOCOL_VERSION = 1
CHECKPOINT_FORMAT = "langgraph-jsonplus-v1"
SNAPSHOT_PROTOCOL_HEADER = "X-Mosswork-Snapshot-Protocol"
EVENT_ACCESS_ERRORS = frozenset(
    {"CREDIT_EXHAUSTED", "MODEL_PRICING_MISSING", "CREDIT_STREAM_LIMIT", "SERVER_TOOL_DENIED"}
)


def event_access_error(code: object, details: object = None) -> str | None:
    if isinstance(code, str) and code in EVENT_ACCESS_ERRORS:
        return code
    if (
        code == "FORBIDDEN"
        and isinstance(details, dict)
        and details.get("reason") == "server_tool_denied"
    ):
        return "SERVER_TOOL_DENIED"
    return None
