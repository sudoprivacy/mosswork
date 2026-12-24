"""One owner-authenticated Nexus attachment for a standalone ACP chat turn."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path, PurePosixPath
from typing import Literal

from pydantic import BaseModel, ConfigDict

from octop.infra.db.repos.acp import Engine

from .acp_protocol import MEMORY_METHOD
from .chat import AcpChat, HostContext, HostSkill
from .cohost import ManagedSessionSnapshot, ManagedStart
from .context import _require_completion
from .mailbox import ControllerMailboxStreams
from .operation_review import OperationReview
from .sdk import (
    ConnectAssertion,
    ControllerSdkCommand,
    ControllerSdkConfiguration,
    ControllerSdkConnection,
)


class NexusProfile(BaseModel):
    """Operator-owned deployment file. Browser settings cannot select an issuer or command."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, str_min_length=1)
    owner_id: str
    agent_id: str
    issuer_endpoint: str
    server_name: str
    model: str
    model_mount: str
    workspace: str | None = None
    node_executable: str
    controller_entry: str
    runtime: Literal["managed_child", "cohost"] = "managed_child"

    @classmethod
    def read(cls, home: Path, *, engine: Engine = "sudocode") -> NexusProfile:
        try:
            data = cls.model_validate_json((home / "nexus.json").read_bytes())
            if data.runtime == "cohost":
                if (
                    engine != "sudocode"
                    or data.workspace is not None
                    or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", data.agent_id)
                ):
                    raise ValueError
            elif data.workspace is None:
                raise ValueError
            for path in (data.workspace, data.model_mount):
                if path is not None and (
                    not PurePosixPath(path).is_absolute() or ".." in PurePosixPath(path).parts
                ):
                    raise ValueError
            for item in (
                data.node_executable,
                data.controller_entry,
                "agent.pem",
                "agent-key.pem",
                "ca.pem",
            ):
                if not (home / item).is_file():
                    raise ValueError
            data.command()
            return data
        except (OSError, ValueError):
            raise ValueError("Invalid private Nexus deployment profile") from None

    def command(self) -> ControllerSdkCommand:
        return ControllerSdkCommand(Path(self.node_executable), Path(self.controller_entry))

    def workspace_for(self, thread: str) -> str:
        if self.runtime == "cohost":
            # Use the user-runtime project convention. The live PID and the ACP
            # transcript are both unavailable at first workspace allocation.
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", thread):
                raise PermissionError("Invalid project identity")
            return f"/agents/{self.agent_id}/workspaces/{thread}"
        if not self.workspace:
            raise PermissionError("Missing child workspace")
        return self.workspace

    def binding(self, home: Path) -> str:
        # Preserve existing child placements. Changing the runtime changes the binding.
        return hashlib.sha256(
            json.dumps(self.model_dump(exclude_defaults=True), sort_keys=True).encode()
            + b"\0"
            + (home / "ca.pem").read_bytes()
        ).hexdigest()


def _read_policy(home: Path) -> dict[str, object]:
    policy = json.loads((home / "egress-policy.json").read_bytes())
    if not isinstance(policy, dict):
        raise ValueError("Missing operator egress policy")
    return policy


@asynccontextmanager
async def nexus_chat(
    home: Path,
    binding: str,
    resume: str | None,
    check_access: ConnectAssertion,
    *,
    thread: str,
    engine: Engine = "sudocode",
    operations: OperationReview | None = None,
    skill: HostSkill | None = None,
    context: HostContext | None = None,
    require_context: bool = False,
) -> AsyncIterator[tuple[AcpChat, str]]:
    def resolve() -> NexusProfile:
        profile = NexusProfile.read(home, engine=engine)
        if profile.binding(home) != binding:
            raise PermissionError("Nexus placement changed")
        return profile

    profile = await asyncio.to_thread(resolve)
    workspace = profile.workspace_for(thread)
    config = ControllerSdkConfiguration(
        profile.owner_id,
        profile.issuer_endpoint,
        home / "ca.pem",
        home / "agent.pem",
        home / "agent-key.pem",
        server_name=profile.server_name,
    )

    admitted_policy: dict[str, object] | None = None

    async def authorize(method: str, payload: str) -> None:
        # An open mailbox carries many polls per reply. Reauthorize effects
        # after SDK waits without querying the product store per output chunk.
        if method in {"controller.session.receive", "controller.session.close"}:
            return
        if method == "controller.session.send":
            frame = json.loads(payload)
            if frame.get("method") == "session/cancel":
                return
            if frame.get("method") in ("session/prompt", MEMORY_METHOD):
                # The SDK may have waited behind another operation after the
                # dashboard bound its session. Refuse a changed deployment.
                await asyncio.to_thread(resolve)
                if (
                    admitted_policy is None
                    or await asyncio.to_thread(_read_policy, home) != admitted_policy
                ):
                    raise PermissionError("Nexus policy changed before dispatch")
        await _require_completion(check_access())

    sdk = await ControllerSdkConnection.connect(
        profile.command(),
        config,
        before_connect=check_access,
        before_dispatch=authorize,
        required_operations=frozenset(
            {
                "call",
                "session.open",
                "session.send",
                "session.receive",
                "session.close",
                "egress.assert",
            }
        ),
    )
    try:
        cohost = profile.runtime == "cohost"
        args: dict[str, object] = {
            "agent_id": profile.agent_id,
            "model": profile.model,
        }
        if cohost:
            args["repos"] = [{"alias": "workspace", "host_path": workspace}]
        else:
            args["managed_child"] = True
        if resume is not None:
            args["resume_session_id"] = resume
        start = ManagedStart.parse_rpc(
            await sdk.call("managed_agent.start_session_v1", json.dumps(args), "")
        )
        execution = start.execution()
        if execution.endpoint.agent != profile.agent_id:
            raise PermissionError("Unexpected managed allocation")

        async def verify(opened: str | None = None) -> None:
            raw = await sdk.call(
                "managed_agent.get_session_v1", json.dumps({"session_id": execution.process_id}), ""
            )
            state = ManagedSessionSnapshot.parse_rpc(raw)
            if (
                not state.matches(execution)
                or state.agent_id != profile.agent_id
                or state.owner_id != profile.owner_id
                or state.model != profile.model
                or state.durable_session_id != (opened or start.durable_session_id)
            ):
                raise PermissionError("Unexpected managed identity or state")
            if opened is not None:
                if state.state != "ready" or (cohost and opened != start.durable_session_id):
                    raise PermissionError("Unexpected ACP session after open")
            elif cohost:
                # The in-process provider owns a transcript before ACP initialization.
                # Its driver may have transitioned to ready by the time we read back.
                if (
                    not start.durable_session_id
                    or (resume is not None and start.durable_session_id != resume)
                    or state.state not in {"warming_up", "ready"}
                    or state.prepared_resume_session_id is not None
                ):
                    raise PermissionError("Unexpected cohost session")
            elif (
                start.durable_session_id is not None
                or state.state != "warming_up"
                or state.prepared_resume_session_id != resume
            ):
                raise PermissionError("Unexpected managed child session")

        try:
            await verify()
            streams = await ControllerMailboxStreams.attach(
                sdk, execution.endpoint, check_attachment=check_access
            )
        except BaseException:
            # No mailbox is available to close. Only request withdrawal of
            # this allocation on this controller. A PID alone can be reused.
            with suppress(Exception):
                await sdk.call(
                    "managed_agent.cancel_v2",
                    json.dumps(
                        {
                            "session_id": execution.process_id,
                            "channel_id": execution.endpoint.channel_id,
                        }
                    ),
                    "",
                )
            raise
        chat = AcpChat(streams.reader, streams.writer)
        try:
            session = await chat.open(
                workspace,
                resume,
                engine=engine,
                operations=operations,
                context=context,
                skill=skill,
                require_context=require_context,
            )
            policy = await asyncio.to_thread(_read_policy, home)
            await sdk.assert_egress_policy(profile.model_mount, policy)
            await verify(session)
            admitted_policy = policy
            yield chat, session
        finally:
            try:
                await streams.close()
            finally:
                await chat.close()
    finally:
        await sdk.close()
