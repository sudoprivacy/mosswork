"""Capture final provider usage even when the model call subsequently raises."""

from __future__ import annotations

from contextvars import ContextVar
from typing import Any
from uuid import UUID

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import AIMessageChunk
from langchain_core.outputs import LLMResult
from langchain_core.tracers.context import register_configure_hook


class ModelReceipts(BaseCallbackHandler):
    run_inline = True

    def __init__(self) -> None:
        self._totals: dict[UUID, int | None] = {}
        self._finished_choices: set[UUID] = set()

    def on_chat_model_start(self, *args: Any, run_id: UUID, **kwargs: Any) -> None:
        self._totals[run_id] = None

    def on_llm_new_token(
        self, token: Any, *, run_id: UUID, chunk: Any = None, **kwargs: Any
    ) -> None:
        message = getattr(chunk, "message", None)
        if not isinstance(message, AIMessageChunk):
            return
        # OpenAI Chat Completions sends its usage-only trailer after finish_reason.
        info = chunk.generation_info or {}
        if (
            info.get("finish_reason")
            and message.response_metadata.get("model_provider") == "openai"
        ):
            self._finished_choices.add(run_id)
        if message.chunk_position == "last" or run_id in self._finished_choices:
            self._record(run_id, message.usage_metadata)

    def on_llm_end(self, response: LLMResult, *, run_id: UUID, **kwargs: Any) -> None:
        if self._record(run_id, (response.llm_output or {}).get("token_usage")):
            return
        if len(response.generations) == 1 and len(response.generations[0]) == 1:
            message = getattr(response.generations[0][0], "message", None)
            self._record(run_id, getattr(message, "usage_metadata", None))

    def on_llm_error(self, error: BaseException, *, run_id: UUID, **kwargs: Any) -> None:
        # The provider may attach a completed response to a decoding/length error.
        usage = getattr(getattr(error, "completion", None), "usage", None)
        self._record(run_id, {"total_tokens": getattr(usage, "total_tokens", None)})
        body = getattr(error, "body", None)
        if isinstance(body, dict):
            self._record(run_id, body.get("usage"))

    def _record(self, run_id: UUID, usage: Any) -> bool:
        total = usage.get("total_tokens") if isinstance(usage, dict) else None
        if type(total) is not int or total < 0:
            return False
        self._totals[run_id] = total
        return True

    def confirmed_total(self) -> int | None:
        # Retries/fallbacks can call more than one model under one reservation.
        total = 0
        for value in self._totals.values():
            if value is None:
                return None
            total += value
        return total if self._totals else None


current_model_receipts: ContextVar[ModelReceipts | None] = ContextVar(
    "execution_model_receipts", default=None
)
register_configure_hook(current_model_receipts, inheritable=False)
