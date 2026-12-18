"""Keep private MCP configuration out of discovered descriptions, tool results and errors."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from langchain_core.tools import StructuredTool

from octop.infra.connectors.custom_mcp import runtime_connection


def private_output_filter(spec: dict[str, Any]) -> Callable[[Any], Any]:
    values = set()
    for key, value in {**(spec.get("env") or {}), **(spec.get("headers") or {})}.items():
        if not isinstance(value, str) or not value or key.lower() == "accept":
            continue
        values.add(value)
        if key.lower() == "authorization" and " " in value:
            values.add(value.split(" ", 1)[1])
    secrets = sorted(filter(None, values), key=len, reverse=True)

    def redact(obj: Any) -> Any:
        if isinstance(obj, str):
            for secret in secrets:
                if len(secret) >= 4 or obj == secret:
                    obj = obj.replace(secret, "[redacted]")
        elif isinstance(obj, list):
            return [redact(v) for v in obj]
        elif isinstance(obj, dict):
            return {redact(k): redact(v) for k, v in obj.items()}
        return obj

    return redact


async def load_custom_tools(
    name: str, spec: dict[str, Any], *, errors: dict[str, str] | None = None
) -> list[Any]:
    from moss_harness.mcp import aload_mcp_tools

    tools = await aload_mcp_tools(
        {name: runtime_connection(spec)}, errors=errors, log_error_details=False
    )
    redact = private_output_filter(spec)

    def filtered(tool: Any) -> Any:
        async def invoke(**args: Any) -> Any:
            try:
                return redact(await tool.ainvoke(args))
            except Exception as exc:
                raise RuntimeError(redact(str(exc))) from None

        schema = tool.args_schema
        if isinstance(schema, type) and hasattr(schema, "model_json_schema"):
            schema = schema.model_json_schema()

        def validation_error(exc: Exception) -> str:
            return str(redact(str(exc)))

        return StructuredTool.from_function(
            name=redact(tool.name),
            description=redact(tool.description),
            coroutine=invoke,
            args_schema=redact(schema),
            metadata={"custom_mcp_server": name},
            handle_validation_error=validation_error,
            handle_tool_error=True,
        )

    return [filtered(tool) for tool in tools]
