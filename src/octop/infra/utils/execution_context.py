"""Context shared with leaf persistence code without importing orchestration."""

from contextvars import ContextVar

execution_run_id: ContextVar[str | None] = ContextVar("mosswork_execution_run_id", default=None)

# Only command-local loopback endpoints and ephemeral client handles belong here.
command_service_env: ContextVar[dict[str, str] | None] = ContextVar(
    "command_service_env", default=None
)
