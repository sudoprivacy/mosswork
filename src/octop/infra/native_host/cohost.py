"""Prepare and check owner-bound executions through the existing cohost RPCs."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from .context import (
    HostBinding,
    HostUnavailable,
    NativeHostPort,
    _require_completion,
    _required_strings,
)


@dataclass(frozen=True, slots=True, repr=False)
class CohostSessionEndpoint:
    """Original acp-mailbox/1 endpoint projection, not a native grant."""

    channel_id: str
    agent: str
    controller: str
    transcript: str

    def __post_init__(self) -> None:
        _required_strings(self.channel_id, self.agent, self.controller, self.transcript)
        if not re.fullmatch(r"/conversations/[a-f0-9]{32}/transcript", self.transcript):
            raise ValueError("Require the original native transcript endpoint")


@dataclass(frozen=True, slots=True, repr=False)
class PublishedCohostExecution:
    """Original live registry handle and endpoint; durable identity stays separate."""

    process_id: str
    endpoint: CohostSessionEndpoint
    workspace_path: str

    def __post_init__(self) -> None:
        _required_strings(self.process_id, self.workspace_path)
        if (
            len(self.process_id) > 128
            or not re.fullmatch(r"(?:[A-Za-z0-9_-]+|[1-9][0-9]*\.[0-9]+)", self.process_id)
            or not isinstance(self.endpoint, CohostSessionEndpoint)
        ):
            raise ValueError("Require an original published cohost execution")


class OwnerAuthenticatedNexusConnection(Protocol):
    """Existing shared SDK call on the trusted owner's delegated mTLS connection.

    The original-execution proof must establish this same connection's owner,
    placement and incarnation before any RPC. There is no connection constructor
    or credential parser here. Deployment bearer tokens must not override mTLS.
    """

    async def call(self, method: str, payload: str, auth_token: str) -> str: ...


class _Endpoint(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")

    protocol: Literal["acp-mailbox/1"]
    channel_id: str = Field(min_length=1)
    agent: str = Field(min_length=1)
    controller: str = Field(min_length=1)
    transcript: str = Field(pattern=r"^/conversations/[a-f0-9]{32}/transcript$")


class ManagedSessionSnapshot(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")

    session_id: str = Field(min_length=1)
    agent_id: str = Field(min_length=1)
    owner_id: str = Field(min_length=1)
    durable_session_id: str | None = Field(default=None, min_length=1)
    prepared_resume_session_id: str | None = Field(default=None, min_length=1)
    workspace_path: str = Field(min_length=1)
    state: Literal["registered", "warming_up", "ready", "busy", "awaiting_input", "terminated"]
    session_endpoint: _Endpoint
    model: str | None = None

    @classmethod
    def parse_rpc(cls, raw: str) -> ManagedSessionSnapshot:
        return cls.model_validate(_response(raw))

    def matches(self, execution: PublishedCohostExecution) -> bool:
        return (
            self.session_id == execution.process_id
            and self.workspace_path == execution.workspace_path
            and self.session_endpoint.model_dump(exclude={"protocol"}) == asdict(execution.endpoint)
        )


class ManagedStart(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")

    session_id: str = Field(min_length=1)
    session_endpoint: _Endpoint
    workspace_path: str = Field(min_length=1)
    durable_session_id: str | None = None

    @classmethod
    def parse_rpc(cls, raw: str) -> ManagedStart:
        return cls.model_validate(_response(raw))

    def execution(self) -> PublishedCohostExecution:
        endpoint = self.session_endpoint
        return PublishedCohostExecution(
            self.session_id,
            CohostSessionEndpoint(
                endpoint.channel_id, endpoint.agent, endpoint.controller, endpoint.transcript
            ),
            self.workspace_path,
        )


def _invalid_constant(_value: str) -> None:
    raise ValueError("Non-JSON constant in native response")


def _response(raw: str) -> object:
    body = json.loads(raw, parse_constant=_invalid_constant)
    if isinstance(body, dict):
        if "error" in body:
            raise HostUnavailable("Native execution lookup failed")
        if "result" in body:
            body = body["result"]
    return body


ExecutionProof = Callable[[PublishedCohostExecution], Awaitable[None]]
AdmissionCheck = Callable[[HostBinding, PublishedCohostExecution], Awaitable[None]]


class ManagedResumeUnconfirmed(HostUnavailable):
    """A resume may have allocated a child. Its owner must reconcile custody."""

    def __init__(self, execution: PublishedCohostExecution | None) -> None:
        super().__init__("Original managed resume could not be confirmed")
        self.execution = execution


class ManagedResumeCancelled(asyncio.CancelledError):
    """Keep the original allocation evidence when the caller is cancelled."""

    def __init__(self, execution: PublishedCohostExecution | None) -> None:
        super().__init__("Original managed resume was interrupted")
        self.execution = execution


async def prepare_managed_resume(
    binding: HostBinding,
    connection: OwnerAuthenticatedNexusConnection,
    *,
    model: str,
    authorize_start: Callable[[HostBinding], Awaitable[None]],
    assert_current_execution: ExecutionProof,
    assert_admission: AdmissionCheck,
) -> CohostRuntimeHost:
    """Prepare one fixed-profile child for the original durable conversation.

    The caller owns the delegated connection and serializes allocation for the
    conversation. Its start assertion checks current authority and confirms prior
    writer retirement. The SDK rechecks the actual grant before dispatch. On an
    uncertain result, the owner must reconcile the original request before trying
    again. This function does not retry, send ACP, or stop a live execution.
    """
    _required_strings(model)
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", binding.native.durable_session_id):
        raise ValueError("Require the original durable session ID")
    await _require_completion(authorize_start(binding))
    try:
        raw = await connection.call(
            "managed_agent.start_session_v1",
            json.dumps(
                {
                    "agent_id": binding.native.agent_id,
                    "model": model,
                    "managed_child": True,
                    "resume_session_id": binding.native.durable_session_id,
                }
            ),
            "",
        )
    except asyncio.CancelledError:
        raise ManagedResumeCancelled(None) from None
    execution = None
    try:
        started = ManagedStart.parse_rpc(raw)
        execution = started.execution()
        if (
            started.durable_session_id is not None
            or execution.endpoint.agent != binding.native.agent_id
        ):
            raise HostUnavailable("Managed resume returned an unexpected channel")
        host = CohostRuntimeHost(
            binding,
            execution,
            connection,
            assert_current_execution=assert_current_execution,
            assert_admission=assert_admission,
        )
        await host._check_admission(binding, load_state="prepared")
    except asyncio.CancelledError:
        raise ManagedResumeCancelled(execution) from None
    except Exception:
        raise ManagedResumeUnconfirmed(execution) from None
    return host


_LoadState = Literal["established", "prepared", "prepared_or_established"]


class CohostRuntimeHost(NativeHostPort):
    """NativeHostPort implementation for the pinned managed-session read contract.

    The mandatory execution proof belongs to the existing native host authority:
    original incarnation, authenticated owner/endpoint and exact prepared durable
    binding. Before ACP attachment it must not require this consumer's pending
    initialize/load to have completed. Effect readiness additionally requires the
    actual ACP load/handshake and qualified managed I/O parity; a matching RPC
    snapshot alone cannot establish those separate gates.
    The mandatory admission callback consumes the shared policy implementation
    for this same connection/allocation; no policy is evaluated independently.
    """

    def __init__(
        self,
        binding: HostBinding,
        execution: PublishedCohostExecution,
        connection: OwnerAuthenticatedNexusConnection,
        *,
        assert_current_execution: ExecutionProof,
        assert_admission: AdmissionCheck,
    ) -> None:
        self._binding, self._execution, self._connection = binding, execution, connection
        self._assert_current_execution = assert_current_execution
        self._assert_admission = assert_admission

    @property
    def execution(self) -> PublishedCohostExecution:
        return self._execution

    async def check_current(self, binding: HostBinding) -> None:
        await self._check_current(binding, load_state="established")

    async def _check_current(self, binding: HostBinding, *, load_state: _LoadState) -> None:
        if binding != self._binding:
            raise PermissionError("Execution does not belong to this host binding")
        try:
            await _require_completion(self._assert_current_execution(self._execution))
            raw = await self._connection.call(
                "managed_agent.get_session_v1",
                json.dumps({"session_id": self._execution.process_id}),
                "",
            )
            snapshot = ManagedSessionSnapshot.parse_rpc(raw)
            if (
                snapshot.owner_id != binding.native.owner_id
                or snapshot.agent_id != binding.native.agent_id
            ):
                raise PermissionError("Execution does not belong to the bound owner and Agent")
            active = (
                load_state != "prepared"
                and snapshot.durable_session_id == binding.native.durable_session_id
                and snapshot.state in {"ready", "busy", "awaiting_input"}
            )
            prepared = (
                load_state != "established"
                and snapshot.state == "warming_up"
                and snapshot.durable_session_id is None
                and snapshot.prepared_resume_session_id == binding.native.durable_session_id
            )
            if not snapshot.matches(self._execution) or not (active or prepared):
                raise HostUnavailable("Original managed execution is no longer ready")
            # The RPC may yield while the original host is replaced or load is
            # revoked. Do not infer a native incarnation from the public handle.
            await _require_completion(self._assert_current_execution(self._execution))
        except PermissionError:
            raise PermissionError("Current cohost execution access denied") from None
        except Exception:
            raise HostUnavailable("Current cohost execution is unavailable") from None

    async def check_admission(self, binding: HostBinding) -> None:
        await self._check_admission(binding, load_state="established")

    async def check_prepared_session_load(
        self, binding: HostBinding, *, admit: bool = False
    ) -> None:
        if admit:
            await self._check_admission(binding, load_state="prepared_or_established")
        else:
            await self._check_current(binding, load_state="prepared_or_established")

    async def _check_admission(self, binding: HostBinding, *, load_state: _LoadState) -> None:
        await self._check_current(binding, load_state=load_state)
        try:
            await _require_completion(self._assert_admission(binding, self._execution))
        except PermissionError:
            raise PermissionError("Current cohost admission denied") from None
        except Exception:
            raise HostUnavailable("Current cohost admission is unavailable") from None
        await self._check_current(binding, load_state=load_state)
