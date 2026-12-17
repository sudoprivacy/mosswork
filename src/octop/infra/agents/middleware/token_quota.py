"""Reject agent turns when the acting user has exhausted their token quota."""

from __future__ import annotations

import json
import logging
from typing import Any

from langchain.agents.middleware import AgentMiddleware
from langgraph.config import get_config
from moss_harness.middleware.runtime import runtime_config

from octop.infra.credits.holds import mark_settlement_failed, settle_hold
from octop.infra.credits.runtime_billing import billed_stream
from octop.infra.gateway.process.usage_record import _message_usage
from octop.infra.users.resource_policy import (
    assert_credit_precheck_available,
    assert_token_quota_available,
)
from octop.infra.utils.asyncio import offload


def request_model_ref(request: Any, configured: object) -> str | None:
    """Prefer the priced catalog ref, then the bound chat model's id."""
    model = getattr(request, "model", None)
    actual = (getattr(model, "metadata", None) or {}).get("mosswork_model_ref")
    if isinstance(actual, str) and actual.strip():
        return actual.strip()
    if isinstance(configured, str) and configured.strip():
        return configured.strip()
    raw = getattr(model, "model_name", None) or getattr(model, "model", None)
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def _chunk_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    content = getattr(value, "content", None)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict):
                parts.append(str(part.get("text") or ""))
        return "".join(parts)
    return str(value)


def _estimate_request_tokens(request: Any) -> tuple[int, int]:
    """Rough prompt size and the caller's max output, used only to size a hold."""
    messages = getattr(request, "messages", None) or []
    chunks: list[str] = [_chunk_text(message) for message in messages]
    system = getattr(request, "system_message", None)
    if system is None:
        system = getattr(request, "system_prompt", None)
    chunks.append(_chunk_text(system))
    tools = getattr(request, "tools", None) or []
    for tool in tools:
        schema = getattr(tool, "args_schema", None)
        if schema is None:
            schema = tool
        try:
            chunks.append(json.dumps(schema, default=str, ensure_ascii=False))
        except TypeError:
            chunks.append(str(schema))
    prompt_tokens = max(1, len("".join(chunks)) // 4)
    settings = getattr(request, "model_settings", None) or {}
    if not isinstance(settings, dict):
        settings = {}
    raw_output = settings.get("max_tokens") or settings.get("max_completion_tokens") or 1024
    try:
        max_output = max(1, int(raw_output))
    except (TypeError, ValueError):
        max_output = 1024
    return prompt_tokens, max_output


def configurable_user_id() -> int | None:
    try:
        configurable = dict(get_config().get("configurable") or {})
    except RuntimeError:
        return None
    raw = configurable.get("user")
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str) and raw.isdigit():
        return int(raw)
    return None


class TokenQuotaMiddleware(AgentMiddleware[Any, Any]):
    """Check the acting user's lifetime token total before an agent turn."""

    def __init__(self, *, policy_repo: Any, usage_repo: Any) -> None:
        super().__init__()
        self._policies = policy_repo
        self._usage = usage_repo

    def _enforce(self) -> None:
        user_id = configurable_user_id()
        if user_id is not None:
            assert_token_quota_available(self._policies, self._usage, user_id)
            assert_credit_precheck_available(self._policies, user_id, None)

    def before_agent(self, state: Any, runtime: Any) -> None:
        del state, runtime
        self._enforce()

    async def abefore_agent(self, state: Any, runtime: Any) -> None:
        del state, runtime
        await offload(self._enforce)

    async def awrap_model_call(self, request: Any, handler: Any) -> Any:
        """Re-check balance and hold one stream slot for every model round."""
        configurable = runtime_config(request).get("configurable") or {}
        user_id = configurable_user_id()
        db = getattr(self._policies, "_db", None)
        model_ref = request_model_ref(request, configurable.get("model"))
        turn_key = configurable.get("turn_key")
        prompt_tokens, max_output_tokens = _estimate_request_tokens(request)
        if user_id is None or db is None:
            return await handler(request)
        await offload(assert_token_quota_available, self._policies, self._usage, user_id)
        async with billed_stream(
            db,
            user_id,
            model_ref,
            prompt_tokens=prompt_tokens,
            max_output_tokens=max_output_tokens,
            turn_key=turn_key,
        ) as hold_id:
            response = await handler(request)
            if hold_id is None:
                return response
            messages = getattr(response, "result", None)
            message = messages[-1] if isinstance(messages, list) and messages else response
            sample = _message_usage(message)
            if not sample:
                if response is not None:
                    await offload(
                        mark_settlement_failed,
                        db,
                        hold_id,
                        usage={},
                        error="model usage metadata missing",
                    )
                return response
            call_id, counts = sample
            usage_id = None
            try:
                agent = configurable.get("agent_id")
                thread = configurable.get("thread_id")
                if agent and thread:
                    usage_id = await offload(
                        self._usage.record,
                        agent_id=str(agent),
                        thread_id=str(thread),
                        user_id=user_id,
                        model=model_ref or counts["model"],
                        gateway_call_id=call_id or None,
                        source=configurable.get("mosswork_usage_source", "chat"),
                        credit_hold_id=hold_id,
                        **{
                            key: counts[key]
                            for key in (
                                "input_tokens",
                                "uncached_input_tokens",
                                "cache_read_tokens",
                                "cache_write_tokens",
                                "output_tokens",
                                "reasoning_tokens",
                            )
                        },
                    )
                await offload(
                    settle_hold, db, hold_id, counts, usage_id, require_link=usage_id is not None
                )
            except Exception as exc:
                await offload(mark_settlement_failed, db, hold_id, usage=counts, error=str(exc))
                logging.getLogger(__name__).exception("deferred model settlement hold=%s", hold_id)
            return response


__all__ = ["TokenQuotaMiddleware", "configurable_user_id"]
