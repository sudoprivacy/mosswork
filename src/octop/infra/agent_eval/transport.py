"""Use the same authenticated HTTP and chat WebSocket entry points as the dashboard."""

from __future__ import annotations

import json
import re
from collections.abc import AsyncGenerator, Callable
from contextlib import aclosing
from dataclasses import dataclass
from typing import Any

import httpx
from websockets.asyncio.client import connect

from octop.infra.agent_eval.spec import ExpertVersion, relative_path

MAX_ARTIFACT_BYTES = 8 * 1024 * 1024


class EvaluationError(Exception):
    """An error whose short code is safe to record in an evaluation report."""

    def __init__(
        self, code: str, *, turn_finished: bool = False, execution_id: str | None = None
    ) -> None:
        super().__init__(code)
        self.turn_finished = turn_finished
        self.execution_id = execution_id


def origin(value: str) -> httpx.URL:
    url = httpx.URL(value)
    if (
        url.scheme not in {"http", "https"}
        or not url.host
        or url.userinfo
        or url.path not in {"", "/"}
        or url.query
        or url.fragment
    ):
        raise ValueError("expected an HTTP or HTTPS origin without credentials or a path")
    return url


def error_code(payload: object, fallback: str) -> str:
    if isinstance(payload, dict):
        error = payload.get("error", payload)
        if isinstance(error, dict):
            code = error.get("error_code") or error.get("code")
            if isinstance(code, str) and re.fullmatch(r"[a-zA-Z0-9_.]{1,80}", code):
                return code
    return fallback


@dataclass(frozen=True)
class Turn:
    text: str
    execution_id: str | None
    tokens: int | None


FrameSource = Callable[[httpx.URL, dict[str, Any]], AsyncGenerator[dict[str, Any], None]]


async def websocket_frames(
    url: httpx.URL, payload: dict[str, Any]
) -> AsyncGenerator[dict[str, Any], None]:
    async with connect(str(url)) as socket:
        await socket.send(json.dumps(payload))
        async for message in socket:
            frame = json.loads(message)
            if isinstance(frame, dict):
                yield frame


class TestServer:
    def __init__(
        self,
        client: httpx.AsyncClient,
        url: httpx.URL,
        token: str,
        *,
        frames: FrameSource = websocket_frames,
    ) -> None:
        self.client = client
        self.url = url
        self.token = token
        self.frames = frames

    async def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        response = await self.client.request(method, path, **kwargs)
        if not response.is_success:
            try:
                payload = response.json()
            except ValueError:
                payload = None
            raise EvaluationError(error_code(payload, f"http_{response.status_code}"))
        return response

    async def create_agent(self, title: str, version: ExpertVersion) -> str:
        response = await self._request(
            "POST",
            "/api/agents",
            json={
                "name": title,
                "system_prompt": version.system_prompt,
                "template_name": version.template_name,
                "skill_package_ids": version.skill_package_ids,
                "default_model": version.model,
                "temperature": version.temperature,
                "max_tokens": version.max_tokens,
                "max_iters": version.max_iters,
                "mcp_servers": [],
                "knowledge_base_ids": [],
            },
        )
        return str(response.json()["agent_id"])

    async def fixture(self, agent: str, path: str, blob: bytes) -> None:
        await self._request(
            "POST",
            f"/api/agents/{agent}/workspace/upload",
            params={"path": path, "from_workspace": "true"},
            files={"file": ("fixture", blob, "application/octet-stream")},
        )

    async def thread(self, agent: str) -> str:
        response = await self._request(
            "POST", f"/api/agents/{agent}/threads", json={"execution_mode": "server"}
        )
        return str(response.json()["thread_id"])

    async def workspace(self, agent: str, thread: str) -> str:
        response = await self._request("GET", f"/api/agents/{agent}/threads/{thread}/workspace")
        workspace = response.json()
        if workspace["location"] != "server":
            raise EvaluationError("server_workspace_required")
        return relative_path(workspace["root"])

    async def chat(
        self, agent: str, thread: str, prompt: str, evaluation: dict[str, str], *, model: str
    ) -> Turn:
        url = self.url.copy_with(
            scheme="wss" if self.url.scheme == "https" else "ws",
            path=f"/api/agents/{agent}/chat/ws",
            params={"token": self.token},
        )
        text: list[str] = []
        execution = None
        tokens = None
        error = None
        payload = {
            "type": "user_turn",
            "thread_id": thread,
            "text": prompt,
            "model": model,
            "client_request_id": evaluation["attempt_id"],
            "evaluation": evaluation,
            "conversation_mode": "craft",
            "mcp_servers": [],
            "knowledge_base_ids": [],
        }
        async with aclosing(self.frames(url, payload)) as frames:
            async for frame in frames:
                if frame.get("thread_id") not in (None, thread):
                    continue
                execution = frame.get("execution_id") or execution
                kind = frame.get("type")
                if kind == "error":
                    error = error_code(frame, "execution_error")
                    if error == "execution_result_unknown":
                        break
                if (
                    kind == "hitl_required"
                    or frame.get("state") == "awaiting_approval"
                    or frame.get("hitl_paused")
                ):
                    raise EvaluationError("approval_required", execution_id=execution)
                if kind == "token" and isinstance(frame.get("content"), str):
                    text.append(frame["content"])
                usage = frame.get("usage")
                if (
                    kind == "usage"
                    and isinstance(usage, dict)
                    and type(usage.get("total_tokens")) is int
                ):
                    tokens = (tokens or 0) + usage["total_tokens"]
                if kind == "turn.ended" and (error or frame.get("failed")):
                    raise EvaluationError(
                        error or "execution_failed", turn_finished=True, execution_id=execution
                    )
                if kind == "done":
                    state = frame.get("execution_state")
                    if error or state not in (None, "completed"):
                        raise EvaluationError(
                            error or f"execution_{state}",
                            turn_finished=state in (None, "completed", "failed", "cancelled"),
                            execution_id=execution,
                        )
                    return Turn("".join(text), execution, tokens)
        raise EvaluationError(error or "chat_disconnected", execution_id=execution)

    async def artifact(self, agent: str, path: str) -> bytes | None:
        async with self.client.stream(
            "GET",
            f"/api/agents/{agent}/workspace/download",
            params={"path": path, "from_workspace": "true"},
        ) as response:
            if response.status_code == 404:
                return None
            if not response.is_success:
                raise EvaluationError(f"artifact_http_{response.status_code}")
            result = bytearray()
            async for chunk in response.aiter_bytes():
                result.extend(chunk)
                if len(result) > MAX_ARTIFACT_BYTES:
                    raise EvaluationError("artifact_size_limit")
            return bytes(result)

    async def cleanup(self, agent: str) -> None:
        await self._request("DELETE", f"/api/agents/{agent}")
