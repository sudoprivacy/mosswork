"""SudoCode interaction v1 wire facts, never a second decision journal."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Annotated, Literal, Self

from pydantic import Field, JsonValue, model_validator

from moss_harness.acp.runtime_status import EngineFact

Revision = Annotated[int, Field(ge=0, le=2**53 - 1)]
Identity = Annotated[str, Field(min_length=1)]


class InteractionAnswer(EngineFact):
    id: Identity
    value: str
    label: str | None = None


class AnswersReply(EngineFact):
    kind: Literal["answers"]
    answers: tuple[InteractionAnswer, ...]

    @model_validator(mode="before")
    @classmethod
    def wire_array(cls, value: object) -> object:
        if isinstance(value, dict) and isinstance(value.get("answers"), list):
            return {**value, "answers": tuple(value["answers"])}
        return value


class PermissionReply(EngineFact):
    kind: Literal["permission"]
    approved: bool
    reason: str | None = None


class CancelledReply(EngineFact):
    kind: Literal["cancelled"]
    reason: str


InteractionReply = Annotated[AnswersReply | PermissionReply | CancelledReply, Field(discriminator="kind")]


class InteractionDecision(EngineFact):
    interaction_id: Identity
    revision: Annotated[int, Field(ge=1, le=2**53 - 1)]
    reply: InteractionReply


class InteractionRequest(EngineFact):
    kind: Literal["question", "permission"]
    # Preserve the native presentation, including exact plan text and tool
    # arguments. Only SudoCode interprets approval and validates these fields.
    request: dict[str, JsonValue]


class InteractionRecord(EngineFact):
    id: Identity
    source: Identity
    revision: Revision
    created_at_ms: Revision
    updated_at_ms: Revision
    request: InteractionRequest
    origin: dict[str, JsonValue]
    status: Literal["pending", "resolved", "delivered", "superseded"]
    reply: InteractionReply | None
    execution: dict[str, JsonValue] | None = None


class InteractionSnapshot(EngineFact):
    session_id: Identity
    revision: Revision
    requests: Annotated[tuple[InteractionRecord, ...], Field(max_length=64)]

    @model_validator(mode="before")
    @classmethod
    def wire_array(cls, value: object) -> object:
        if isinstance(value, dict) and isinstance(value.get("requests"), list):
            return {**value, "requests": tuple(value["requests"])}
        return value

    @model_validator(mode="after")
    def unique_requests(self) -> Self:
        if len({request.id for request in self.requests}) != len(self.requests):
            raise ValueError("Duplicate interaction request ID")
        return self


class InteractionResult(EngineFact):
    request_id: Identity
    status: Literal["pending", "resolved", "delivered", "superseded"]
    execution: dict[str, JsonValue] | None
    result: JsonValue


class OrderedInteractionProjection:
    """Observe notifications in wire order; RPC receipts cannot roll them back."""

    def __init__(self, session_id: str) -> None:
        self._session_id = session_id
        self._snapshot: InteractionSnapshot | None = None
        self._delivery_lock = asyncio.Lock()

    def parse(self, payload: object) -> InteractionSnapshot:
        candidate = InteractionSnapshot.model_validate(payload)
        if candidate.session_id != self._session_id:
            raise ValueError("Foreign interaction session")
        return candidate.model_copy(deep=True)

    def observe(self, payload: object) -> None:
        candidate = self.parse(payload)
        current = self._snapshot
        if current is not None:
            if candidate.revision < current.revision:
                raise ValueError("Interaction revision moved backwards")
            if candidate.revision == current.revision and candidate != current:
                raise ValueError("Interaction changed without a revision")
        self._snapshot = candidate

    def invalidate(self) -> None:
        self._snapshot = None

    async def deliver_current(self, revision: int, sink: Callable[[InteractionSnapshot], Awaitable[None]]) -> None:
        async with self._delivery_lock:
            current = self._snapshot
            if current is not None and current.revision == revision:
                await sink(current.model_copy(deep=True))
