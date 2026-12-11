"""Retry middleware that exposes retry progress to the company runtime stream."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from langchain.agents.middleware import ModelRetryMiddleware
from langchain.agents.middleware._retry import calculate_delay, should_retry_exception
from langgraph.config import get_stream_writer
from langgraph.errors import GraphBubbleUp


class EmittingModelRetryMiddleware(ModelRetryMiddleware):
    """Report attempt boundaries alongside streamed model output."""

    async def awrap_model_call(
        self,
        request: Any,
        handler: Callable[[Any], Awaitable[Any]],
    ) -> Any:
        # Use the graph stream so each marker is ordered with that attempt's tokens.
        writer = get_stream_writer()
        for attempt in range(self.max_retries + 1):
            writer({"type": "model_attempt", "status": "started"})
            try:
                result = await handler(request)
            except GraphBubbleUp:
                raise
            except Exception as exc:
                attempts_made = attempt + 1
                if not should_retry_exception(exc, self.retry_on):
                    raise
                if attempt < self.max_retries:
                    writer(
                        {
                            "type": "model_attempt",
                            "status": "retrying",
                            "attempt": attempt + 1,
                            "max_attempts": self.max_retries,
                            "error": str(exc),
                        }
                    )
                    delay = calculate_delay(
                        attempt,
                        backoff_factor=self.backoff_factor,
                        initial_delay=self.initial_delay,
                        max_delay=self.max_delay,
                        jitter=self.jitter,
                    )
                    if delay > 0:
                        await asyncio.sleep(delay)
                else:
                    return self._handle_failure(exc, attempts_made)
            else:
                writer({"type": "model_attempt", "status": "completed"})
                return result
        raise RuntimeError("Unexpected: retry loop completed without returning")
