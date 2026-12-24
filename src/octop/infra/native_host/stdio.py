"""A private ACP stdio transport. The caller owns the conversation, not the PID."""

from __future__ import annotations

import asyncio
import os
import sys
from asyncio import create_subprocess_exec
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from shutil import which

from octop.infra.backend.isolation import isolation_enabled
from octop.infra.db.repos.acp import Engine

from .chat import AcpChat, HostContext, HostSkill
from .operation_review import OperationReview


def local_endpoint(home: Path, engine: Engine = "sudocode") -> Path | None:
    """Docker deployments accept only the operator's private sandbox socket."""
    if not home.is_absolute():
        raise ValueError("Require an absolute ACP profile path")
    socket = home / "acp.sock"
    if engine not in ("sudocode", "deepagent"):
        raise ValueError("Unknown ACP engine")
    direct = (home / f"{engine}.json").is_file()
    if any(
        (home / f"{name}.json").exists()
        for name in ("sudocode", "deepagent", "nexus")
        if name != engine
    ):
        raise ValueError("Ambiguous ACP profile")
    if isolation_enabled():
        if direct or socket.is_symlink() or not socket.is_socket():
            raise ValueError("Require an isolated local ACP socket")
        return socket
    if not direct or socket.exists() or socket.is_symlink():
        raise ValueError("Require a dedicated local ACP profile")
    return None


@asynccontextmanager
async def _sandbox_stdio(
    endpoint: Path,
) -> AsyncIterator[tuple[asyncio.StreamReader, asyncio.StreamWriter]]:
    # One connection owns one isolated ACP process. No host process fallback.
    async with asyncio.timeout(10):
        reader, writer = await asyncio.open_unix_connection(endpoint)
    try:
        yield reader, writer
    finally:
        writer.close()
        with suppress(ConnectionError):
            await writer.wait_closed()


@asynccontextmanager
async def _engine_stdio(
    *, config_home: Path, workspace: Path, engine: Engine
) -> AsyncIterator[tuple[asyncio.StreamReader, asyncio.StreamWriter]]:
    # The operator installs the executable and profile. Never merge dashboard
    # runner settings, the service environment or a workspace .env into it.
    def prepare() -> tuple[list[str], dict[str, str]]:
        workspace.mkdir(mode=0o700, parents=True, exist_ok=True)
        home = workspace.parent / "home"
        home.mkdir(mode=0o700, exist_ok=True)
        env = {
            "HOME": str(home),
            "PATH": os.environ.get("PATH", os.defpath),
            "NO_COLOR": "1",
        }
        if os.name == "nt":
            env.update(USERPROFILE=str(home), SYSTEMROOT=os.environ["SYSTEMROOT"])
        if engine == "deepagent":
            # macOS otherwise forwards even loopback provider traffic to the system HTTP proxy.
            env["NO_PROXY"] = "127.0.0.1,localhost,::1"
            return [
                sys.executable,
                "-I",
                "-m",
                "octop.infra.native_host.deep_agent",
                str(config_home),
            ], env
        binary = which("scode")
        if not binary:
            raise RuntimeError("Local SudoCode is not configured")
        env["SUDO_CODE_CONFIG_HOME"] = str(config_home)
        return [str(Path(binary).absolute()), "--permission-mode", "read-only", "acp"], env

    argv, env = await asyncio.to_thread(prepare)
    child = await create_subprocess_exec(
        *argv,
        cwd=workspace,
        env=env,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    assert child.stdin is not None and child.stdout is not None
    try:
        yield child.stdout, child.stdin
    finally:
        child.stdin.close()
        try:
            await asyncio.wait_for(child.wait(), 3)
        except TimeoutError:
            with suppress(ProcessLookupError):
                child.kill()
            await child.wait()


@asynccontextmanager
async def stdio_chat(
    home: Path,
    workspace: Path,
    resume: str | None,
    *,
    engine: Engine = "sudocode",
    operations: OperationReview | None = None,
    skill: HostSkill | None = None,
    context: HostContext | None = None,
    require_context: bool = False,
) -> AsyncIterator[tuple[AcpChat, str]]:
    endpoint = await asyncio.to_thread(local_endpoint, home, engine)
    if endpoint is None:
        connection = _engine_stdio(config_home=home, workspace=workspace, engine=engine)
        cwd = str(workspace)
    else:
        connection = _sandbox_stdio(endpoint)
        cwd = "/workspace"
    async with connection as streams:
        chat = AcpChat(*streams)
        try:
            yield (
                chat,
                await chat.open(
                    cwd,
                    resume,
                    engine=engine,
                    operations=operations,
                    context=context,
                    skill=skill,
                    require_context=require_context,
                    require_prompt=engine == "sudocode" and endpoint is None,
                ),
            )
        finally:
            await chat.close()
