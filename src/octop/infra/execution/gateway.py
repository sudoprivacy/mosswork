"""Adapt existing chat/channel streams to durable execution without changing frames."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import uuid
from collections.abc import AsyncGenerator, AsyncIterator
from dataclasses import asdict, replace
from typing import Any

from langchain_core.messages import BaseMessage, messages_from_dict, messages_to_dict
from moss_gateway.models import InboundMessage, MessageEvent

from octop.infra.db.repos.execution import ExecutionConflict
from octop.infra.execution import checkpoint_resume
from octop.infra.execution.admission import CurrentAdmissionRequired
from octop.infra.execution.service import ExecutionService, current_execution, public_frames
from octop.infra.gateway.cli.events import message_event_to_cli_chunks
from octop.infra.gateway.hitl.coordinator import HitlStreamContext
from octop.infra.gateway.process.message_keys import (
    resolve_user_id_for_message,
    session_key_from_message,
)
from octop.infra.gateway.process.stream_project import project_chunks
from octop.infra.gateway.slash.catalog import HITL_APPROVAL_COMMANDS
from octop.infra.gateway.slash.parser import parse_slash
from octop.infra.identity.request_principal import CanonicalAuthenticatedRequest
from octop.infra.utils.error_context import valid_identifier

logger = logging.getLogger(__name__)


class GatewayExecution:
    def __init__(self, server: Any, service: ExecutionService) -> None:
        self.server, self.service = server, service
        self.processor = server.app_runtime.gateway.processor
        service.handler = self.execute
        service.cancel = server.app_runtime.agent_registry.cancel_stream

    @property
    def should_submit(self) -> bool:
        return current_execution.get() is None

    async def admit_human_dashboard(
        self,
        principal: CanonicalAuthenticatedRequest,
        *,
        agent: str,
        thread: str,
        key: str,
        request: dict[str, Any],
    ) -> dict[str, Any]:
        """Use the same queue with an opaque actor and an existing thread.

        The WebSocket consumer requires current resource/action grants before
        admission. The actual backend repeats admission after queue waits.
        Integer target ownership is attribution, never the actor's authority.
        """
        admissions = self.service.human_admissions
        if admissions is None or type(principal) is not CanonicalAuthenticatedRequest:
            raise CurrentAdmissionRequired("current_human_admission_required")
        payload = json.loads(json.dumps(request))
        if payload.get("thread_id") != thread or not key:
            raise ExecutionConflict("original_request_selection_required")
        await principal.revalidate()
        row = await self.service.io.run(self.server.services.thread_repo.get, thread)
        if row is None or row.agent_id != agent:
            raise ExecutionConflict("thread_not_owned")
        return await admissions.submit(
            principal,
            user=row.user_id,
            agent=agent,
            thread=thread,
            operation="chat",
            key=key,
            request={"mode": "harness", "request": payload, "message_indices": []},
        )

    async def cron(self, command: Any) -> None:
        await self.server.employee_resources.authorize(command.user_id, command.agent_id)
        at = command.scheduled_at or "manual:" + uuid.uuid4().hex
        run = await self.service.io.run(self.service.repo.scheduled, command.cron_id, at)
        if run is None:
            gateway = self.server.app_runtime.gateway
            session = gateway.require_session(command.agent_id, command.session_key)
            if session.user_id != command.user_id:
                raise ExecutionConflict("thread_not_owned")
            thread = session.thread_id
            if command.fresh_thread:
                thread = await gateway.thread_registry.reset_by_session_key(command.session_key)
            payload = asdict(replace(command, fresh_thread=False, scheduled_at=at))
            run = await self.service.io.run(
                self.service.repo.submit,
                user=command.user_id,
                agent=command.agent_id,
                thread=thread,
                operation="cron",
                key=command.cron_id + ":" + at,
                request={"mode": "cron", "command": payload},
                schedule=(command.cron_id, at),
            )
        if run["user_id"] != command.user_id or run["agent_id"] != command.agent_id:
            raise ExecutionConflict("execution_identity_conflict")
        async for _ in self.service.replay(run["run_id"], user=command.user_id):
            pass
        final = await self.service.io.run(self.service.repo.get, run["run_id"])
        if not final or final["state"] != "completed":
            raise ExecutionConflict("cron_execution_incomplete")

    async def manager_stream(
        self,
        agent: str,
        request: dict[str, Any],
        *,
        call: bool = False,
        admission: CanonicalAuthenticatedRequest | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        request = copy.deepcopy(request)
        admissions = self.service.human_admissions
        if admissions is not None:
            if type(admission) is not CanonicalAuthenticatedRequest:
                raise CurrentAdmissionRequired("current_human_admission_required")
            await admission.revalidate()
        elif admission is not None:
            raise CurrentAdmissionRequired("canonical_queue_not_configured")
        thread = str(request.get("thread_id") or "")
        row = await self.service.io.run(self.server.services.thread_repo.get, thread)
        if row is None or row.agent_id != agent:
            raise ExecutionConflict("thread_not_owned")
        if admissions is None:
            await self.server.employee_resources.authorize(row.user_id, agent)
        payload = dict(request)
        message_indices = []
        if isinstance(payload.get("messages"), list):
            messages = []
            for index, item in enumerate(payload["messages"]):
                if isinstance(item, BaseMessage):
                    message_indices.append(index)
                    item = messages_to_dict([item])[0]
                messages.append(item)
            payload["messages"] = messages
        payload = json.loads(json.dumps(payload, default=_json_value))
        key = str(payload.pop("client_request_id", None) or uuid.uuid4().hex)
        queued = {
            "mode": "call" if call else "harness",
            "request": payload,
            "message_indices": message_indices,
        }
        if admissions is not None:
            assert admission is not None
            run = await admissions.submit(
                admission,
                user=row.user_id,
                agent=agent,
                thread=thread,
                operation="call" if call else "cron",
                key=key,
                request=queued,
            )
        else:
            run = await self.service.io.run(
                self.service.repo.submit,
                user=row.user_id,
                agent=agent,
                thread=thread,
                operation="call" if call else "cron",
                key=key,
                request=queued,
            )
        async for event in self.service.replay(run["run_id"], user=row.user_id):
            for frame in event["payload"].get("frames", []):
                yield frame

    async def _identity(self, message: InboundMessage) -> tuple[str, int, str, str]:
        registry = self.server.app_runtime.agent_registry
        agent = str(message.tenant_id or "")
        row = await self.service.io.run(registry.get_row, agent)
        user = resolve_user_id_for_message(message, agent_owner_id=row.user_id if row else None)
        if not user:
            raise ExecutionConflict("thread_not_owned")
        threads = self.server.app_runtime.gateway.thread_registry
        session = session_key_from_message(message, agent_id=agent)
        thread = str((message.metadata or {}).get("thread_id") or "")
        if not thread:
            thread = await threads.get_or_create_by_key(
                session_key=session,
                agent_id=agent,
                user_id=user,
                channel_type=message.channel_type or "unknown",
            )
        await self.server.employee_resources.authorize(user, agent)
        return agent, user, session, thread

    async def admit(self, message: InboundMessage, *, mode: str) -> dict[str, Any] | None:
        """Commit before a transport queue can delay delivery. HITL uses commands."""
        if self.service.human_admissions is not None:
            # This legacy adapter has only message metadata, not a sealed HTTP
            # human or verified IM claim. Never reconstruct one from that data.
            raise CurrentAdmissionRequired("canonical_inbound_adapter_required")
        agent, user, session, thread = await self._identity(message)
        # IM message IDs are unique within a channel, not across all providers.
        if not message.metadata.get("client_request_id"):
            message_id = message.metadata.get("message_id")
            message.metadata["client_request_id"] = (
                "im:"
                + hashlib.sha256(
                    json.dumps([message.channel_id, session, message_id]).encode()
                ).hexdigest()
                if message_id
                else uuid.uuid4().hex
            )
        cmd = parse_slash(message.text)
        hitl = getattr(self.processor, "hitl_coordinator", None)
        if (cmd is not None and cmd.name in HITL_APPROVAL_COMMANDS) or (
            cmd is None
            and message.text.strip()
            and hitl is not None
            and hitl.resolve_ask_pending(
                session, agent_id=agent, user_id=user, thread_id=message.metadata.get("thread_id")
            )
            is not None
        ):
            previous = await self.service.io.run(
                self.service.repo.by_request,
                user=user,
                operation="chat",
                key=message.metadata["client_request_id"],
            )
            # A delivery retry of the original prompt must not answer its own
            # newly opened ask_user_question card.
            if previous is None:
                return None
        payload = message.model_dump(mode="json")
        metadata = dict(payload.get("metadata") or {})
        key = str(
            metadata.pop("client_request_id", None)
            or metadata.get("message_id")
            or uuid.uuid4().hex
        )
        # Connection IDs/timestamps are delivery details, not request identity.
        metadata.pop("ws_connection_id", None)
        source = (
            valid_identifier(metadata.pop("source_request_id", None)) if mode == "dashboard" else ""
        )
        if source and metadata.get("request_id") == source:
            # Preserve the queued payload shape for retries of pre-merge continuations.
            metadata.pop("request_id")
        payload["metadata"] = {**metadata, "thread_id": thread}
        payload.pop("timestamp", None)
        if mode == "dashboard":
            # WebSocketChannel adds mutable routing metadata to the subject.
            payload["channel_subject"] = {"subject_id": str(user)}
        elif isinstance(payload.get("channel_subject"), dict):
            payload["channel_subject"].pop("first_seen", None)
            payload["channel_subject"].pop("last_seen", None)
        request = {"mode": mode, "message": payload}
        if source:
            request["source_request_id"] = source
        return await self.service.io.run(
            self.service.repo.submit,
            user=user,
            agent=agent,
            thread=thread,
            operation="chat",
            key=key,
            request=request,
        )

    async def inbound(self, message: InboundMessage, *, mode: str) -> AsyncIterator[Any]:
        run = await self.admit(message, mode=mode)
        if run is None:
            async for control in self._control_events(message):
                if mode == "channel":
                    yield control
                else:
                    for frame in message_event_to_cli_chunks(control):
                        yield {**frame, "thread_id": message.metadata.get("thread_id")}
            return
        async for event in self.service.replay(run["run_id"], user=run["user_id"]):
            if mode != "channel":
                for frame in public_frames(event, run=run["run_id"], thread=run["thread_id"]):
                    yield frame
                continue
            body = event["payload"]
            if body.get("frames"):
                for frame in body["frames"]:
                    yield MessageEvent.model_validate(frame)

    async def _control_events(self, message: InboundMessage) -> AsyncIterator[MessageEvent]:
        agent, user, session, _ = await self._identity(message)
        hitl = self.processor.hitl_coordinator
        ctx = await self.service.io.run(
            self.processor._slash_ctx,
            agent_id=agent,
            user_id=user,
            channel_type=message.channel_type,
            session_key=session,
            metadata=message.metadata,
        )

        async def resume(
            thread: str, decisions: list[dict[str, Any]], pending: str | None
        ) -> AsyncIterator[MessageEvent]:
            run = await self.service.io.run(self.service.repo.active, thread)
            stream = self.resume(
                agent_id=agent,
                thread_id=thread,
                user_id=user,
                decisions=decisions,
                approval_id=pending,
            )
            if run and json.loads(run["request_json"]).get("mode") == "channel":
                async for frame in stream:
                    if not str(frame.get("type", "")).startswith("execution."):
                        yield MessageEvent.model_validate(frame)
            else:
                async for event in project_chunks(
                    stream,
                    agent_manager=self.server.app_runtime.agent_registry,
                    agent_id=agent,
                    locale=ctx.locale,
                    usage_tracker=None,
                    history_tracker=None,
                    projection_state=None,
                    hitl_coordinator=hitl,
                    hitl_ctx=HitlStreamContext(thread, agent, user, session, message.channel_type),
                ):
                    yield event

        cmd = parse_slash(message.text)
        if cmd is not None:
            events = hitl.iter_slash_resolution(
                cmd,
                ctx,
                agent_manager=self.server.app_runtime.agent_registry,
                locale=ctx.locale,
                persisted_resume=resume,
            )
        else:
            record = hitl.resolve_ask_pending(
                session, agent_id=agent, user_id=user, thread_id=message.metadata.get("thread_id")
            )
            if record is None:
                raise ExecutionConflict("approval_not_pending")
            events = hitl.iter_answer_resolution(
                record,
                message.text,
                agent_manager=self.server.app_runtime.agent_registry,
                locale=ctx.locale,
                persisted_resume=resume,
            )
        async for event in events:
            yield event
        yield MessageEvent.completed()

    async def resume(
        self,
        *,
        agent_id: str,
        thread_id: str,
        user_id: int,
        decisions: list[dict[str, Any]],
        approval_id: str | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        run = await self.service.io.run(self.service.repo.active, thread_id)
        if not run or run["agent_id"] != agent_id or run["user_id"] != user_id:
            raise ExecutionConflict("approval_not_pending")
        pending = approval_id or run["approval_id"]
        if not pending:
            raise ExecutionConflict("approval_not_pending")
        await self.server.employee_resources.authorize(user_id, agent_id)
        key = "approval:" + str(pending)
        await self.service.io.run(
            self.service.repo.command,
            run["run_id"],
            user=user_id,
            key=key,
            kind="approval",
            payload={"approval_id": pending, "decisions": decisions},
        )
        hitl = getattr(self.processor, "hitl_coordinator", None)
        if hitl is not None:
            # Resolve only after the command commits, before a second identical
            # interrupt can be registered with the old process-local card ID.
            status = "rejected" if any(d.get("type") == "reject" for d in decisions) else "approved"
            hitl.store.mark_resolved(str(pending), status)
        async for event in self.service.replay(run["run_id"], user=user_id, after=run["event_seq"]):
            for frame in public_frames(event, run=run["run_id"], thread=thread_id):
                yield frame

    async def _skip_proactive(self, run: dict[str, Any], session_key: str) -> bool:
        reason = await self.service.io.run(
            self.server.app_runtime.proactive_scheduler.scheduled_skip_reason,
            agent_id=run["agent_id"],
            user_id=run["user_id"],
            thread_id=run["thread_id"],
            session_key=session_key,
            created_at=run["created_at"],
        )
        if reason:
            logger.info(
                "Skipping proactive push agent=%s run=%s reason=%s",
                run["agent_id"],
                run["run_id"],
                reason,
            )
        return bool(reason)

    async def execute(
        self, run: dict[str, Any], decision: dict[str, Any] | None
    ) -> AsyncGenerator[dict[str, Any], None]:
        registry = self.server.app_runtime.agent_registry
        agent_id = run["agent_id"]
        managed = registry.uses_managed_backend_for(agent_id)
        request = json.loads(run["request_json"])
        principal = None
        try:
            if self.service.human_admissions is not None:
                active = current_execution.get()
                if active is None or active.run["run_id"] != run["run_id"]:
                    raise CurrentAdmissionRequired("current_human_admission_required")
                principal = await active.canonical_principal()
            if request.get("mode") == "proactive" and await self._skip_proactive(
                run, request["session_key"]
            ):
                yield {"type": "done"}
                return
            if run["agent_id"] in getattr(registry, "_runtime_config_dirty", set()):
                if self.service.human_admissions is not None:
                    raise CurrentAdmissionRequired("canonical_reload_adapter_required")
                await registry._reload_agent(run["agent_id"], except_run=run["run_id"])
            if self.service.human_admissions is None:
                await self.server.employee_resources.authorize(run["user_id"], run["agent_id"])
            if not managed and (
                getattr(registry, "runtime_shards", None) is not None
                or registry._mosswork_harness_or_none(agent_id) is None
            ):
                if principal is not None:
                    await registry.assert_chat_current(
                        agent_id, run["thread_id"], admission=principal, operation="submit"
                    )
                shards = getattr(registry, "runtime_shards", None)
                for attempt in range(11):
                    try:
                        await registry.start(run["agent_id"])
                        break
                    except ExecutionConflict as exc:
                        if (
                            str(exc) != "sandbox_memory_exhausted"
                            or shards is None
                            or attempt == 10
                        ):
                            raise
                        # No model/tool has run yet. Let both workers reclaim
                        # idle slots instead of failing a newly claimed turn.
                        await shards.reap()
                        await asyncio.sleep(1)
        except ExecutionConflict as exc:
            if str(exc) != "sandbox_memory_exhausted":
                raise
            # This rejection is before model/tool execution. Emit a failed receipt
            # instead of locking the thread forever as an unknown external effect.
            from octop.infra.errors import ErrorCode, MossworkError

            user = await self.service.io.run(self.server.services.user_repo.get, run["user_id"])
            error = MossworkError.localized(
                ErrorCode.SANDBOX_MEMORY_EXHAUSTED, getattr(user, "locale", "en")
            )
            yield {
                "type": "error",
                "message": error.message,
                "error": error.message,
                "code": error.code.value,
                "retry_after": 5,
            }
            return
        for index in request.get("message_indices", []):
            message = request["request"]["messages"][index]
            request["request"]["messages"][index] = messages_from_dict([message])[0]
        resumed_stream = None
        stream: Any
        turn = request.get("request", {})
        messages = turn.get("messages") if isinstance(turn, dict) else None
        control_text = (
            request["mode"] == "harness"
            and run["operation"] == "chat"
            and self.service.human_admissions is None
            and "canonical_actor" not in request
            and isinstance(messages, list)
            and len(messages) == 1
            and isinstance(messages[0], dict)
            and messages[0].get("role") == "user"
            and isinstance(messages[0].get("content"), str)
        )
        if control_text:
            row = await self.service.io.run(self.server.services.thread_repo.get, run["thread_id"])
            if (
                row is None
                or (row.agent_id, row.user_id) != (run["agent_id"], run["user_id"])
                or turn.get("thread_id") != run["thread_id"]
                or turn.get("user", str(row.user_id)) != str(row.user_id)
            ):
                raise ExecutionConflict("thread_not_owned")
        can_seal = (
            self.service.node_channel is not None
            and run.get("guarded_claim")
            and self.service.human_admissions is None
            and not managed
            and checkpoint_resume.eligible(run, request)
        )
        if "checkpoint_resume" in run:
            if (
                decision is None
                or self.service.human_admissions is not None
                or managed
                or not checkpoint_resume.eligible(run, request)
            ):
                raise ExecutionConflict("checkpoint_resume_unavailable")
            stream = self._resume_checkpoint(registry, run, request["request"], decision)
            resumed_stream = stream
        elif decision is not None:
            stream = self.processor.iter_hitl_resume_chunks(
                agent_id=run["agent_id"],
                thread_id=run["thread_id"],
                user_id=run["user_id"],
                decisions=decision["decisions"],
            )
            resumed_stream = stream
            if request.get("mode") == "channel":
                message = InboundMessage.model_validate(request["message"])
                ctx = self.processor._slash_ctx(
                    agent_id=run["agent_id"],
                    user_id=run["user_id"],
                    channel_type=message.channel_type,
                    session_key=session_key_from_message(message, agent_id=run["agent_id"]),
                    metadata=message.metadata,
                )
                stream = project_chunks(
                    stream,
                    agent_manager=registry,
                    agent_id=run["agent_id"],
                    locale=ctx.locale,
                    usage_tracker=None,
                    history_tracker=None,
                    projection_state=None,
                    hitl_coordinator=self.processor.hitl_coordinator,
                    hitl_ctx=HitlStreamContext(
                        run["thread_id"],
                        run["agent_id"],
                        run["user_id"],
                        ctx.session_key,
                        message.channel_type,
                    ),
                )
        elif request["mode"] == "proactive":
            # The session or switch may have changed during a slow cold start.
            if not await self._skip_proactive(run, request["session_key"]):
                await self.server.app_runtime.proactive_scheduler._care_service._run(
                    run["agent_id"], request["session_key"]
                )
            yield {"type": "done"}
            return
        elif request["mode"] in {"cron", "control_cron"}:
            from octop.infra.cron.delivery import CronDeliveryCommand

            delivery = self.server.app_runtime.cron_manager._delivery_service
            command = CronDeliveryCommand(**request["command"])
            if request["mode"] == "control_cron":
                await delivery.deliver(command, admitted_thread=run["thread_id"])
            else:
                await delivery.deliver(command)
            yield {"type": "done"}
            return
        elif request["mode"] == "call":
            result = await registry.call(run["agent_id"], request["request"])
            yield {
                "type": "execution.result",
                "result": json.loads(json.dumps(result, default=_json_value)),
            }
            return
        elif request["mode"] == "harness":
            turn = request["request"]
            if control_text:
                turn = {**turn, "user": str(run["user_id"])}
            if can_seal:
                turn = {**turn, "metadata": checkpoint_resume.run_metadata(run)}
            stream = registry.stream(run["agent_id"], turn)
            if can_seal:
                stream = self._seal_stream(registry, run, stream)
        elif request["mode"] == "channel":
            stream = self.processor(InboundMessage.model_validate(request["message"]))
        else:
            stream = self.processor.iter_turn_chunks(
                InboundMessage.model_validate(request["message"])
            )
        if control_text and (decision is None or "checkpoint_resume" in run):
            stream = self.processor.record_harness_turn(
                stream,
                agent_id=run["agent_id"],
                thread_id=run["thread_id"],
                request=turn if decision is None else {},
                resume=decision is not None,
            )
            resumed_stream = stream
        try:
            async for frame in stream:
                if isinstance(frame, MessageEvent):
                    yield frame.model_dump(mode="json")
                else:
                    # Existing stream chunks use datetimes and LangChain values in
                    # metadata; normalize only objects exposing the public dump API.
                    yield json.loads(json.dumps(frame, default=_json_value, ensure_ascii=False))
        finally:
            if resumed_stream is not None:
                await resumed_stream.aclose()

    async def _graph_revision(self, registry: Any, run: dict[str, Any], agent: Any) -> list[Any]:
        row = await self.service.io.run(self.server.services.agent_repo.get, run["agent_id"])
        if not row or row.user_id != run["user_id"] or not row.enabled:
            raise ExecutionConflict("thread_not_owned")
        fields = asdict(row)
        for field in ("last_state", "last_error", "updated_at"):
            fields.pop(field, None)
        return [
            fields,
            getattr(agent, "_mosswork_resource_revision", None),
            getattr(agent, "_mosswork_resource_fingerprint", None),
            registry.get_thread_model(run["agent_id"], run["thread_id"]),
        ]

    async def _seal_stream(
        self, registry: Any, run: dict[str, Any], stream: Any
    ) -> AsyncGenerator[dict[str, Any], None]:
        pauses = []
        try:
            async for frame in stream:
                if frame.get("type") == "hitl_required":
                    pauses.append(frame)
                else:
                    yield frame
        finally:
            await stream.aclose()
        if pauses:
            async with registry._thread_execution_lock(run["agent_id"], run["thread_id"]):
                agent = registry.get_agent(run["agent_id"])
                revision = await self._graph_revision(registry, run, agent)
                seal = await checkpoint_resume.inspect_pause(agent.graph, run, revision)
                if seal is not None and all(
                    checkpoint_resume.matches_request(seal, frame) for frame in pauses
                ):
                    active = current_execution.get()
                    if active is None:
                        raise ExecutionConflict("executor_fenced")
                    await active.request("checkpoint-seal", seal=seal)
                    pauses = [{**pauses[0], "pending_id": seal["approval_id"]}]
        for frame in pauses:
            yield frame

    async def _resume_checkpoint(
        self, registry: Any, run: dict[str, Any], turn: dict[str, Any], decision: dict[str, Any]
    ) -> AsyncGenerator[dict[str, Any], None]:
        from moss_harness.llm.session_header import session_header_scope
        from moss_harness.request import ChatRequest

        from octop.infra.agents.security.hitl_session import hitl_thread_scope
        from octop.infra.utils.turn_failure import turn_model_scope

        agent_id, thread = run["agent_id"], run["thread_id"]
        active = current_execution.get()
        if active is None or active.run is not run:
            raise ExecutionConflict("executor_fenced")

        async def authorize() -> None:
            await self.server.employee_resources.authorize(run["user_id"], agent_id, prepared=True)
            await active.check()

        async with (
            registry._thread_execution_lock(agent_id, thread),
            registry._track_invocation(agent_id),
        ):
            registry._apply_pending_bootstrap_graph_refresh(agent_id)
            agent = registry.get_agent(agent_id)
            turn = registry._prepare_stream_request(agent_id, turn)
            config = ChatRequest.coerce(turn).to_runnable_config()
            revision = await self._graph_revision(registry, run, agent)
            async with agent._invocation():
                with (
                    hitl_thread_scope(thread),
                    session_header_scope(thread),
                    turn_model_scope(registry._stream_model_label(agent_id, turn, thread)),
                ):
                    stream = checkpoint_resume.resume_pause(
                        agent.graph, run, revision, decision, config, authorize
                    )
                    try:
                        async for frame in stream:
                            yield frame
                    finally:
                        await stream.aclose()


def _json_value(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if hasattr(value, "isoformat"):
        return value.isoformat()
    raise TypeError(f"unsupported execution event value: {type(value).__name__}")
