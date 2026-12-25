"""A private Deep Agent worker with a checkpoint store outside its workspace."""

from __future__ import annotations

import asyncio
import json
import sys
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class DeepProfile(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    providers: list[dict[str, Any]] = Field(min_length=1)
    default_model: str = Field(min_length=1)
    system_prompt: str | None = None


async def _managed(
    folder: Path, stack: AsyncExitStack, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> tuple[DeepProfile, tuple[Any, Any]]:
    import httpx

    from .nexus_model import NexusModel, managed_vfs

    def refuse(_: httpx.Request) -> httpx.Response:
        raise PermissionError("Synchronous HTTP transport is disabled")

    failure = "invalid_prelude"
    try:
        async with asyncio.timeout(8):
            # Keep this reader for ACP. The first JSON-RPC line can already be buffered.
            line = await reader.readline()
            if not line.endswith(b"\n") or len(line) > 65536:
                raise ValueError("Invalid bootstrap frame")
            frame = json.loads(line)
            profile = json.loads((folder / "managed-child.json").read_bytes())
            failure = "context_refused"
            vfs = await stack.enter_async_context(managed_vfs(folder, frame, profile))
            model = profile["model"]
            if not isinstance(model, str) or not model.strip() or "/" in model:
                raise ValueError("Expected one managed model")
            config = DeepProfile(
                providers=[
                    {
                        "id": "nexus",
                        "protocol": "openai",
                        "models": [{"id": model}],
                        "base_url": "https://nexus.invalid",
                        "api_key": "unused",
                    }
                ],
                default_model=f"nexus/{model}",
            )
            sync_client = stack.enter_context(
                httpx.Client(transport=httpx.MockTransport(refuse), trust_env=False)
            )
            async_client = await stack.enter_async_context(
                httpx.AsyncClient(
                    transport=NexusModel(vfs, model),
                    trust_env=False,
                    follow_redirects=False,
                )
            )
    except Exception:
        writer.write(json.dumps({"status": "error", "message": failure}).encode() + b"\n")
        await writer.drain()
        raise RuntimeError("Managed context rejected") from None
    writer.write(b'{"status":"ready"}\n')
    await writer.drain()
    return config, (sync_client, async_client)


async def serve(profile: Path, *, managed: bool = False) -> None:
    from acp import run_agent
    from acp.stdio import stdio_streams

    reader, writer = await stdio_streams(limit=65536 if managed else 1024 * 1024)
    async with AsyncExitStack() as stack:
        clients = None
        if managed:
            config, clients = await _managed(profile, stack, reader, writer)
        else:
            config = DeepProfile.model_validate_json((profile / "deepagent.json").read_bytes())

        from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
        from moss_harness import HarnessAgent, HarnessAgentConfig
        from moss_harness.acp.server import build_harness_acp_agent
        from moss_harness.config import ProviderConfig
        from moss_harness.llm.factory import ChatModelFactory

        state = Path.home() / ".deepagent"
        if state.resolve().is_relative_to(Path.cwd()):
            raise ValueError("Private state cannot be inside the tool workspace")
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        saver = await stack.enter_async_context(
            AsyncSqliteSaver.from_conn_string(str(state / "sessions.db"))
        )
        options = HarnessAgentConfig(
            workspace_dir=Path.cwd(),
            providers=[ProviderConfig.from_dict(p) for p in config.providers],
            default_model=config.default_model,
            system_prompt=config.system_prompt,
            checkpointer=saver,
            backend={"type": "filesystem", "virtual_mode": True},
            memory_enabled=False,
            session_log_enabled=False,
            subagents_auto_load=False,
            ask_user_enabled=False,
            team_enabled=False,
            web_search_tools=False,
            model_retry_enabled=False,
        )
        factory = ChatModelFactory(options.providers, agent_config=options, openai_clients=clients)
        stack.push_async_callback(factory.aclose)
        agent = await stack.enter_async_context(HarnessAgent(options, model_factory=factory))
        await run_agent(build_harness_acp_agent(agent), input_stream=writer, output_stream=reader)


if __name__ == "__main__":
    if sys.argv[2:] not in ([], ["--managed"]):
        raise SystemExit("Expected deployment directory and optional --managed")
    asyncio.run(serve(Path(sys.argv[1]), managed=len(sys.argv) == 3))
