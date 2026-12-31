"""Append a session-start time and daily rollover time to model context."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from langchain.agents.middleware import AgentMiddleware, ModelRequest
from langchain_core.messages import SystemMessage

from moss_harness.middleware.runtime import runtime_config


class DateContextMiddleware(AgentMiddleware):
    """Keep the initial context time stable and append a line after midnight."""

    def __init__(self, timezone: str | None = None) -> None:
        self._timezone = timezone or "UTC"
        self._sessions: dict[str, str] = {}

    def _now(self) -> datetime:
        try:
            return datetime.now(ZoneInfo(self._timezone))
        except (KeyError, ValueError):
            return datetime.now().astimezone()

    @staticmethod
    def _thread_id(request: ModelRequest) -> str:
        config = runtime_config(request).get("configurable")
        if isinstance(config, dict):
            value = config.get("thread_id") or config.get("session_id")
            if value:
                return str(value)
        return "__anonymous__"

    @staticmethod
    def _append(system: SystemMessage | None, line: str) -> SystemMessage:
        if system is None:
            return SystemMessage(content=line)
        content = system.content
        if isinstance(content, str):
            return SystemMessage(content=f"{content.rstrip()}\n\n{line}")
        if isinstance(content, list):
            return SystemMessage(content=[*content, {"type": "text", "text": line}])
        return SystemMessage(content=f"{content}\n\n{line}")

    def _request_with_context(self, request: ModelRequest):
        now = self._now()
        thread_id = self._thread_id(request)
        previous_date = self._sessions.get(thread_id)
        if previous_date is None:
            line = f"Session started at {now.isoformat(timespec='seconds')}."
        elif previous_date != now.date().isoformat():
            line = f"Current date/time updated to {now.isoformat(timespec='seconds')}."
        else:
            return request
        self._sessions[thread_id] = now.date().isoformat()
        return request.override(system_message=self._append(request.system_message, line))

    def wrap_model_call(self, request, handler):
        return handler(self._request_with_context(request))

    async def awrap_model_call(self, request, handler):
        return await handler(self._request_with_context(request))


__all__ = ["DateContextMiddleware"]
