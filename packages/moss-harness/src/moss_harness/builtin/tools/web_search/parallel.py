"""Anonymous Parallel MCP web search.

The hosted endpoint permits low-rate anonymous search without an API key. The
MCP session is opened per invocation so the built-in provider does not need to
perform network I/O while an agent is being constructed.
"""

from __future__ import annotations

import os

import anyio
import httpx
from langchain_core.tools import tool
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.types import CallToolResult, TextContent

PARALLEL_MCP_URL = "https://mcp.parallel.ai/mcp"


def parallel_result_text(result: CallToolResult) -> str:
    return "\n".join(item.text for item in result.content if isinstance(item, TextContent))


async def request_parallel_search(
    objective: str, search_queries: list[str], *, api_key: str = "", timeout: float = 45
) -> CallToolResult:
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else None
    with anyio.fail_after(timeout):
        async with (
            httpx.AsyncClient(headers=headers, timeout=timeout) as client,
            streamable_http_client(PARALLEL_MCP_URL, http_client=client) as (read, write, _),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            return await session.call_tool("web_search", {"objective": objective, "search_queries": search_queries})


@tool
async def parallel_search_web_search(
    objective: str,
    search_queries: list[str],
) -> str:
    """Search the web with Parallel and return source excerpts.

    Args:
        objective: The information the search should establish.
        search_queries: One or more focused queries to run.
    """
    try:
        result = await request_parallel_search(
            objective, search_queries, api_key=os.environ.get("PARALLEL_API_KEY", "").strip()
        )
    except Exception as exc:
        return f"Error: Parallel search failed: {exc}"
    if result.isError:
        return f"Error: Parallel search failed: {parallel_result_text(result)}"
    return parallel_result_text(result) or result.model_dump_json(exclude_none=True)


__all__ = ["parallel_result_text", "parallel_search_web_search", "request_parallel_search"]
