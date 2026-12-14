"""Run the Mosswork consumer against SudoCode and its loopback model fixture."""

import asyncio
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from acp.connection import Connection
from tools.accept_cohost_acp import FixtureAuthority

from octop.infra.native_host.acp import CohostAcpSession
from octop.infra.native_host.context import (
    CohostSessionBinding,
    HostBinding,
    HostSelection,
    resolve_trusted_host,
)

pytestmark = pytest.mark.skipif(
    os.environ.get("MOSSWORK_ACP_RUNTIME_E2E") != "1" or not os.environ.get("SCODE_MOCK_MODEL_BIN"),
    reason="Select native ACP acceptance with SCODE_BIN and SCODE_MOCK_MODEL_BIN",
)


class ReviewAuthority(FixtureAuthority):
    async def authorize(self, principal, binding, operation, resource_ref):
        await self.check_current(principal, binding)
        assert resource_ref == "test-execution"
        assert operation in {
            "session_load",
            "session_prompt",
            "session_interaction_configure",
            "session_interaction_read",
            "session_interaction_reply",
        }


@asynccontextmanager
async def child(command, cwd, env, *, service=False):
    process = await asyncio.create_subprocess_exec(
        *command, cwd=cwd, env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE
    )
    try:
        yield process
    finally:
        process.stdin.close()
        if service and process.returncode is None:
            process.terminate()
        try:
            await asyncio.wait_for(process.wait(), 5)
        except TimeoutError:
            process.kill()
            await process.wait()


@pytest.mark.parametrize("review", ["question", "plan", "allow", "deny"])
async def test_unanswered_review_survives_restart_and_independent_work(tmp_path, review):
    permission = review in {"allow", "deny"}
    scode = Path(os.environ["SCODE_BIN"]).resolve(strict=True)
    mock = Path(os.environ["SCODE_MOCK_MODEL_BIN"]).resolve(strict=True)
    home, workspace, config = (tmp_path / name for name in ("home", "workspace", "config"))
    for directory in (home, workspace, config):
        directory.mkdir()
    document = workspace / "review.md"
    env = {
        key: value
        for key, value in os.environ.items()
        if key.upper() in {"PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP"}
    }
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        APPDATA=str(home / "roaming"),
        LOCALAPPDATA=str(home / "local"),
        SUDO_CODE_CONFIG_HOME=str(config),
        SUDOCODE_EXPERIMENT_NONBLOCKING_INTERACTIONS="1",
        SUDOCODE_PLAN_FILE=str(document),
    )
    command = [
        scode,
        "--auth",
        "api-key",
        "--model",
        "sonnet",
        "--permission-mode",
        "workspace-write",
        "acp",
    ]
    async with asyncio.timeout(90), child([mock], workspace, env, service=True) as model:
        endpoint = (
            (await model.stdout.readline())
            .decode()
            .strip()
            .removeprefix("MOCK_ANTHROPIC_BASE_URL=")
        )
        assert endpoint.startswith("http://127.0.0.1:")
        (config / "sudocode.json").write_text(
            json.dumps(
                {
                    "auth_modes": {
                        "api-key": {"anthropic": {"baseUrl": endpoint, "apiKey": "test-only"}}
                    },
                    "models": {
                        "claude-sonnet": {
                            "alias": "claude-sonnet",
                            "name": "Fixture Sonnet",
                            "input": ["text"],
                            "providers": {
                                "api-key": {"provider": "anthropic", "model": "claude-sonnet-4-6"}
                            },
                        }
                    },
                }
            ),
            encoding="utf-8",
        )

        async def notifications_only(method, params, notification):
            assert notification

        # Creation belongs to the fixture owner. Mosswork can only load its exact session.
        async with child(command, workspace, env) as seed:
            connection = Connection(notifications_only, seed.stdin, seed.stdout)
            try:
                await connection.send_request(
                    "initialize", {"protocolVersion": 1, "clientCapabilities": {}}
                )
                created = await connection.send_request(
                    "session/new", {"cwd": str(workspace), "mcpServers": []}
                )
                session_id = created["sessionId"]
                first = await connection.send_request(
                    "session/prompt",
                    {
                        "sessionId": session_id,
                        "prompt": [
                            {"type": "text", "text": "PARITY_SCENARIO:single_turn_text seed"}
                        ],
                    },
                )
                assert first["stopReason"] == "end_turn"
            finally:
                await connection.close()

        principal = object()
        binding = HostBinding(
            "human",
            "org",
            HostSelection("agent", "thread"),
            CohostSessionBinding("owner", "native-agent", session_id, str(workspace)),
        )
        completed = asyncio.Queue()
        commits = []

        async def lifecycle(current_binding, fact):
            assert current_binding == binding
            assert fact["kind"] != "error", fact
            if fact["kind"] == "committed":
                commits.append(fact["clientId"])
            elif fact["kind"] == "turn_complete":
                await completed.put(fact["stopReason"])

        async def on_update(method, value):
            pass

        @asynccontextmanager
        async def attached():
            host = await resolve_trusted_host(
                principal, binding.selection, ReviewAuthority(principal, binding)
            )

            async def context(_):
                assert session.context_input().binding == binding
                return "Local acceptance context."

            async with child(command, workspace, env) as engine:
                session = await CohostAcpSession.attach(
                    host,
                    reader=engine.stdout,
                    writer=engine.stdin,
                    execution_cwd=str(workspace),
                    mcp_servers=[],
                    resource_ref="test-execution",
                    resolve_context=context,
                    on_update=on_update,
                    on_input_lifecycle=lifecycle,
                )
                try:
                    yield session
                finally:
                    await session.close()

        output = workspace / "implementation.txt"
        if permission:
            calls = [
                {
                    "id": "edit",
                    "name": "bash",
                    "input": {"command": "printf 'reviewed edit' >> implementation.txt"},
                }
            ]
            reply = {
                "kind": "permission",
                "approved": review == "allow",
                "reason": "Fixture decision",
            }
        elif review == "plan":
            calls = [
                {
                    "id": "review",
                    "name": "write_plan",
                    "input": {
                        "context": "Integration test",
                        "constraints": "Wait for review.",
                        "acceptance": "Complete independent work.",
                        "content": "# Plan\n\nReview the original.",
                    },
                },
                {
                    "id": "premature",
                    "name": "write_file",
                    "input": {"path": "implementation.txt", "content": "premature"},
                },
            ]
            reply = {"kind": "answers", "answers": [{"id": "action", "value": "2"}]}
        else:
            calls = [
                {
                    "id": "colour",
                    "name": "AskUserQuestion",
                    "input": {
                        "questions": [
                            {
                                "id": "colour",
                                "prompt": "Which colour?",
                                "options": [
                                    {"label": "Blue", "value": "blue"},
                                    {"label": "Red", "value": "red"},
                                ],
                            }
                        ]
                    },
                }
            ]
            reply = {
                "kind": "answers",
                "answers": [{"id": "colour", "value": "blue", "label": "Blue"}],
            }
        call_file = workspace / "calls.json"
        call_file.write_text(json.dumps(calls), encoding="utf-8")
        prompt = "PARITY_SCENARIO:tool_concurrency TOOL_BATCH:" + json.dumps(
            {"calls_path": str(call_file)}
        )
        async with attached() as session:
            assert (await session.enable_interactions()).requests == ()
            await session.submit_input("review", prompt, delivery="queue")
            assert await completed.get() == "end_turn"
            (pending,) = (await session.interaction_snapshot()).requests
            assert pending.status == "pending"
            assert pending.request.kind == ("permission" if permission else "question")
            if review == "plan":
                assert (
                    pending.request.request["description"]["Markdown"].encode()
                    == document.read_bytes()
                )
            assert not output.exists()
        call_file.write_text("[]", encoding="utf-8")
        async with attached() as session:
            assert (await session.enable_interactions()).requests == (pending,)
            await session.submit_input(
                "independent", "PARITY_SCENARIO:single_turn_text independent", delivery="queue"
            )
            assert await completed.get() == "end_turn"
            assert (await session.interaction_snapshot()).requests == (pending,)
            assert not output.exists()
            await session.reply_interaction(pending.id, pending.revision, reply)
            assert await completed.get() == "end_turn"
            assert (await session.interaction_snapshot()).requests == ()
            if review == "allow":
                assert output.read_text(encoding="utf-8") == "reviewed edit"
            else:
                assert not output.exists()
            assert commits == [
                "review",
                "independent",
                f"interaction:{pending.id}:{pending.revision + 1}",
            ]
