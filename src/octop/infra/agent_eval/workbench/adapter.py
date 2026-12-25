"""One WorkBench process per attempt, with serialized access to its tool state."""

import asyncio
import json
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any

from langchain_core.tools import StructuredTool, ToolException

from .catalog import WorkBenchCatalog, WorkBenchTask, WorkBenchUnavailable

Progress = Callable[[dict[str, Any]], Awaitable[None]]


class Sandbox:
    def __init__(self, process: asyncio.subprocess.Process):
        self.process = process
        self.lock = asyncio.Lock()

    async def receive(self) -> dict[str, Any]:
        assert self.process.stdout
        line = await self.process.stdout.readline()
        if not line:
            raise WorkBenchUnavailable("WorkBench process stopped")
        data: dict[str, Any] = json.loads(line)
        return data

    async def request(self, payload: dict[str, Any]) -> dict[str, Any]:
        assert self.process.stdin
        async with self.lock:
            self.process.stdin.write(json.dumps(payload).encode() + b"\n")
            await self.process.stdin.drain()
            return await self.receive()

    def tool(self, spec: dict[str, Any], progress: Progress) -> StructuredTool:
        name = spec["name"]

        async def invoke(**kwargs: Any) -> str:
            if any(not isinstance(value, str) for value in kwargs.values()):
                raise ToolException("Use string arguments")
            result = await self.request({"tool": name, "args": kwargs})
            output = result["output"]
            step: dict[str, Any] = {"tool": name, "args": kwargs}
            if name == "email.search_emails" and isinstance(output, str) and output.startswith("["):
                rows = json.loads(output)
                step["matches"] = [
                    {
                        "id": row["email_id"],
                        "time": row["sent_datetime"],
                        "address": row["sender/recipient"],
                        "inbox": row["inbox/outbox"] == "inbox",
                    }
                    for row in rows
                ]
            elif name == "company_directory.find_email_address" and isinstance(output, str):
                step["addresses"] = json.loads(output) if output.startswith("[") else []
            elif name.startswith(
                (
                    "email.delete_",
                    "calendar.delete_",
                    "project_management.delete_",
                    "customer_relationship_manager.delete_",
                )
            ):
                step["deleted"] = str(output).endswith("deleted successfully.")
            await progress({"event": "tool", "step": step})
            return output if isinstance(output, str) else json.dumps(output, ensure_ascii=False)

        return StructuredTool(
            name=name.replace(".", "_"),
            description=spec["description"],
            args_schema=spec["parameters"],
            coroutine=invoke,
            handle_tool_error=True,
        )

    async def verify(self, task: WorkBenchTask) -> dict[str, Any]:
        return await self.request({"task": task.task, "outcome": task.outcome})


@asynccontextmanager
async def sandbox(catalog: WorkBenchCatalog) -> AsyncIterator[Sandbox]:
    script = Path(__file__).resolve().parents[1] / "workbench_verify.py"
    env = {
        key: os.environ[key]
        for key in ("PATH", "SYSTEMROOT", "TMPDIR", "TEMP", "TMP")
        if key in os.environ
    }
    process = await asyncio.create_subprocess_exec(
        str(catalog.python),
        "-I",
        "-X",
        "utf8",
        str(script),
        cwd=catalog.root,
        env=env,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        limit=8 * 1024 * 1024,
    )
    try:
        yield Sandbox(process)
    finally:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
        await process.wait()
