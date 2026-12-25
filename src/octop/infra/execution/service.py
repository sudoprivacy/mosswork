"""Bounded worker loop with durable admission, commands and stream replay."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import suppress
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, cast

from octop.i18n.domains.stream import public_stream_error
from octop.infra.db.repos.execution import TERMINAL, ExecutionRepo
from octop.infra.db.repos.execution import ExecutionConflict as ExecutionConflict
from octop.infra.error_diagnostics import log_exception
from octop.infra.execution.admission import CanonicalRunAdmissions
from octop.infra.execution.node_channel import NodeChannel
from octop.infra.execution.notifications import ExecutionNotifications
from octop.infra.identity.request_principal import CanonicalAuthenticatedRequest
from octop.infra.utils.bounded_io import BoundedIO
from octop.infra.utils.error_context import (
    error_scope,
    execution_request_id,
    request_id,
    valid_identifier,
)
from octop.infra.utils.execution_context import execution_run_id

logger = logging.getLogger(__name__)
_HEARTBEAT_INTERVAL = 5.0
Handler = Callable[[dict[str, Any], dict[str, Any] | None], AsyncGenerator[dict[str, Any], None]]


def public_frames(
    event: dict[str, Any], *, run: str, thread: str, locale: str = "en"
) -> list[dict[str, Any]]:
    from octop.i18n import tr

    body = event["payload"]
    frames = body.get("frames") or [{key: value for key, value in body.items() if key != "failure"}]
    if body.get("type") == "execution.state" and body.get("state") == "unknown":
        failure = body.get("failure") or {}
        reason = failure.get("reason")
        identifier = valid_identifier(failure.get("request_id"))
        message = tr("execution.result_unknown", locale)
        if reason:
            message = f"{tr(reason, locale)} {message}"
        frames = [
            *frames,
            {
                "type": "error",
                "code": "execution_result_unknown",
                "message": message,
                "retryable": False,
                **({"request_id": identifier} if identifier else {}),
            },
        ]
    if (
        body.get("type") == "execution.state"
        and body.get("state") in {"unknown", "failed", "cancelled"}
        and not body.get("frames")
    ):
        frames = [*frames, {"type": "done", "execution_state": body["state"]}]
    return [
        {
            # Historical turns can still contain the retired field in stored frames.
            **{key: value for key, value in frame.items() if key != "diagnostic_id"},
            "execution_id": run,
            "event_seq": event["seq"],
            "event_index": index,
            "thread_id": thread,
        }
        for index, frame in enumerate(frames)
    ]


@dataclass(frozen=True)
class ActiveExecution:
    service: ExecutionService
    run: dict[str, Any]

    @property
    def fence(self) -> tuple[str, str, str, int]:
        return (self.run["run_id"], self.run["node_id"], self.run["incarnation"], self.run["token"])

    async def check(self) -> None:
        if self.service.lease_lost:
            raise ExecutionConflict("executor_fenced")
        if self.service.node_channel is not None:
            await self.service.node_channel.request(
                "check", run_id=self.run["run_id"], token=self.run["token"]
            )
        else:
            await self.service.io.run(self.service.repo.check, *self.fence)

    async def state(self) -> str:
        if self.service.node_channel is not None:
            return str((await self.request("state"))["state"])
        row = await self.service.io.run(self.service.repo.get, self.run["run_id"])
        if row is None:
            raise ExecutionConflict("executor_fenced")
        return str(row["state"])

    async def request(self, action: str, **data: Any) -> Any:
        channel = self.service.node_channel
        assert channel is not None
        return await channel.request(
            action, run_id=self.run["run_id"], token=self.run["token"], **data
        )

    async def pending_commands(self) -> list[dict[str, Any]]:
        if self.service.node_channel is not None:
            return cast(list[dict[str, Any]], await self.request("commands"))
        return await self.service.io.run(self.service.repo.commands, *self.fence)

    async def acknowledge(self, key: str) -> None:
        if self.service.node_channel is not None:
            await self.request("applied", key=key)
        else:
            await self.service.io.run(self.service.repo.applied, *self.fence, key)

    async def canonical_principal(self) -> CanonicalAuthenticatedRequest | None:
        admissions = self.service.human_admissions
        return await admissions.current(self.run) if admissions is not None else None


current_execution: ContextVar[ActiveExecution | None] = ContextVar(
    "mosswork_execution", default=None
)


class ExecutionService:
    def __init__(
        self,
        repo: ExecutionRepo,
        *,
        node: str,
        incarnation: str,
        role: str,
        conninfo: str | None = None,
        container_id: str = "",
        capacity: int | None = None,
        human_admissions: CanonicalRunAdmissions | None = None,
    ) -> None:
        if human_admissions is not None and human_admissions.repo is not repo:
            raise ValueError("Canonical admission must use this exact execution repository")
        self.human_admissions = human_admissions
        self.repo, self.node, self.incarnation, self.role = repo, node, incarnation, role
        self.container_id = container_id
        self.capacity = capacity if capacity is not None else (30 if role == "worker" else 2)
        # Model streams may complete together. Serialize their short database
        # operations without rejecting already-running calls or losing receipts.
        self.io = BoundedIO(workers=2, capacity=32, wait=True)
        self.notifications = ExecutionNotifications(conninfo)
        self.handler: Handler | None = None
        self.cancel: Callable[[str, str], None] | None = None
        self._loops: list[asyncio.Task[None]] = []
        self._active: dict[str, asyncio.Task[None]] = {}
        self._paused: set[str] = set()
        self._accepting = False
        self.lease_lost = False
        self.node_channel: NodeChannel | None = None
        self._sandbox_sample: dict[str, int] = {}

    async def start(self) -> None:
        await self.start_lease()
        if self.role in {"worker", "monolith"}:
            if self.handler is None:
                raise RuntimeError("execution handler is required before starting a worker")
            self._loops.append(asyncio.create_task(self._work(), name="execution-worker"))

    async def start_lease(self) -> None:
        if self._loops:
            return
        from octop.infra.execution.profiles import memory_bytes, node_sandbox_limits

        nano_cpus, pids = node_sandbox_limits()
        configured_capacity = os.environ.get("MOSSWORK_NODE_CAPACITY", "").strip()
        sandbox_slots = int(
            os.environ.get("MOSSWORK_NODE_SANDBOX_SLOTS", configured_capacity or self.capacity)
        )
        tasks_per_sandbox = int(os.environ.get("MOSSWORK_NODE_TASKS_PER_SANDBOX", "1"))
        self.capacity = sandbox_slots * tasks_per_sandbox
        sandbox_memory = memory_bytes(
            os.environ.get(
                "MOSSWORK_NODE_SANDBOX_MEMORY",
                os.environ.get("MOSSWORK_SANDBOX_MEMORY", "256m"),
            )
        )
        if self.node_channel is not None:
            await self.node_channel.request(
                "register",
                container_id=self.container_id,
                capacity=self.capacity,
                sandbox_slots=sandbox_slots,
                tasks_per_sandbox=tasks_per_sandbox,
                sandbox_memory_bytes=sandbox_memory,
                sandbox_nano_cpus=nano_cpus,
                sandbox_pids_limit=pids,
            )
            if os.environ.get("MOSSWORK_DYNAMIC_WORKERS") == "1":
                await self.node_channel.request("heartbeat")
        else:
            await self.io.run(
                self.repo.register,
                self.node,
                self.incarnation,
                self.role,
                container_id=self.container_id,
                capacity=self.capacity,
                sandbox_slots=sandbox_slots,
                tasks_per_sandbox=tasks_per_sandbox,
                sandbox_memory_bytes=sandbox_memory,
                sandbox_nano_cpus=nano_cpus,
                sandbox_pids_limit=pids,
            )
        self._accepting = True
        self.notifications.start()
        self._loops.append(asyncio.create_task(self._heartbeat(), name="execution-heartbeat"))
        if self.node_channel is not None and self.role == "worker" and self.container_id:
            self._loops.append(asyncio.create_task(self._sample_usage(), name="sandbox-usage"))

    async def _sample_usage(self) -> None:
        from octop.infra.execution.sandbox_usage import sample_sandboxes

        while self._accepting:
            try:
                self._sandbox_sample = await asyncio.to_thread(
                    sample_sandboxes, self.node, self.incarnation
                )
            except Exception:
                # Missing statistics must never delay renewal or imply zero usage.
                logger.debug("Docker sandbox statistics unavailable", exc_info=True)
            await asyncio.sleep(15)

    async def _heartbeat(self) -> None:
        clock = asyncio.get_running_loop().time
        while True:
            due = clock() + _HEARTBEAT_INTERVAL
            await asyncio.sleep(_HEARTBEAT_INTERVAL)
            started = clock()
            try:
                if self.node_channel is not None:
                    await self.node_channel.request("heartbeat", payload=self._sandbox_sample)
                else:
                    await self.io.run(self.repo.heartbeat, self.node, self.incarnation)
                    await self.io.run(self.repo.expire_nodes)
            except Exception:
                self._accepting = False
                self.lease_lost = True
                # Cancel local coroutine work too. Stopping children still requires
                # supervisor evidence; task/ownership records remain occupied.
                for task in list(self._active.values()):
                    task.cancel()
                logger.exception("execution heartbeat failed; executor fenced")
                return
            finally:
                delay, elapsed = started - due, clock() - started
                if delay >= 1 or elapsed >= 1:
                    logger.warning(
                        "Slow execution heartbeat node=%s loop_delay=%.3fs renewal=%.3fs",
                        self.node,
                        delay,
                        elapsed,
                    )

    async def _work(self) -> None:
        while self._accepting:
            try:
                while len(self._active) - len(self._paused) < self.capacity:
                    run = (
                        await self.human_admissions.claim(self.node, self.incarnation)
                        if self.human_admissions is not None
                        else await self.node_channel.request(
                            "claim", guarded_claim=True, checkpoint_resume=True
                        )
                        if self.node_channel is not None
                        else await self.io.run(self.repo.claim, self.node, self.incarnation)
                    )
                    # A lease can be lost while the claim is in flight. Leave
                    # the uncertain claim for reconciliation, never execute it.
                    if not self._accepting:
                        return
                    if run is None:
                        break
                    task = asyncio.create_task(
                        self._execute(run), name=f"execution:{run['run_id']}"
                    )
                    self._active[run["run_id"]] = task

                    def finished(done: asyncio.Task[None], identity: str = run["run_id"]) -> None:
                        self._active.pop(identity, None)
                        self._paused.discard(identity)
                        if not done.cancelled():
                            done.exception()

                    task.add_done_callback(finished)
            except Exception:
                logger.exception("execution claim failed")
            await self.notifications.wait()

    async def _commands(self, active: ActiveExecution) -> None:
        while True:
            commands = await active.pending_commands()
            for command in commands:
                if command["kind"] == "cancel" and self.cancel:
                    self.cancel(active.run["agent_id"], active.run["thread_id"])
                    await active.acknowledge(command["command_key"])
            await asyncio.sleep(0.2)

    async def _emit(self, active: ActiveExecution, frames: list[dict[str, Any]]) -> None:
        if frames:
            key = uuid.uuid4().hex
            payload = {"type": "execution.frames", "frames": list(frames)}
            if self.node_channel is None:
                await self.io.run(self.repo.append, *active.fence, key=key, payload=payload)
            else:
                await active.request("event", key=key, payload=payload)
            frames.clear()

    async def _transition(
        self,
        active: ActiveExecution,
        state: str,
        *,
        approval_id: str | None = None,
        final_frames: list[dict[str, Any]] | None = None,
        failure: dict[str, str] | None = None,
    ) -> None:
        if self.node_channel is None:
            await self.io.run(
                self.repo.transition,
                *active.fence,
                state,
                approval_id=approval_id,
                final_frames=final_frames,
                failure=failure,
            )
        else:
            await active.request(
                "transition",
                state=state,
                approval_id=approval_id,
                final_frames=final_frames or [],
                payload=failure or {},
            )

    async def _stream(
        self,
        active: ActiveExecution,
        decision: dict[str, Any] | None,
        commands: asyncio.Task[None],
    ) -> tuple[bool, str | None, list[dict[str, Any]]]:
        assert self.handler is not None
        # This is after queue/capacity waits. The handler/provider checks again
        # after its own locks and applies actual resource/native grants.
        await active.canonical_principal()
        frames: list[dict[str, Any]] = []
        size = 0
        failed = False
        approval: str | None = None
        final_frames: list[dict[str, Any]] = []
        stream = self.handler(active.run, decision)
        deliveries: asyncio.Queue[tuple[bool, Any]] = asyncio.Queue(maxsize=2)

        async def produce() -> None:
            # All generator advances and cleanup must share one asyncio Context:
            # the harness keeps ContextVar scopes open across yielded chunks.
            try:
                try:
                    async for frame in stream:
                        await deliveries.put((False, frame))
                finally:
                    await stream.aclose()
            except asyncio.CancelledError:
                raise
            except BaseException as exc:
                await deliveries.put((True, exc))
            else:
                await deliveries.put((True, None))

        producer = asyncio.create_task(produce())
        pending: asyncio.Future[Any] | None = None
        try:
            while True:
                if pending is None:
                    pending = asyncio.ensure_future(deliveries.get())
                done, _ = await asyncio.wait({pending, commands}, timeout=0.075)
                if commands in done:
                    await commands
                if not done:
                    await self._emit(active, frames)
                    size = 0
                    continue
                finished, frame = pending.result()
                pending = None
                if finished:
                    if frame is not None:
                        raise frame
                    break
                if frame.get("type") in {"done", "completed", "execution.result"}:
                    final_frames.append(frame)
                    continue
                # Handler owns conversion from harness objects to public JSON.
                size += len(json.dumps(frame, ensure_ascii=False).encode())
                if size > 64 * 1024:
                    await self._emit(active, frames)
                    size = len(json.dumps(frame, ensure_ascii=False).encode())
                frames.append(frame)
                kind = frame.get("type")
                if kind == "error":
                    failed = True
                if kind == "hitl_required":
                    approval = str(
                        frame.get("pending_id")
                        or frame.get("request", {}).get("pending_id")
                        or frame.get("request", {}).get("id")
                        or uuid.uuid4().hex
                    )
                elif frame.get("metadata", {}).get("execution_approval_id"):
                    approval = str(frame["metadata"]["execution_approval_id"])
                if kind not in {"token", "delta", "tool_call_chunk"}:
                    await self._emit(active, frames)
                    size = 0
            await self._emit(active, frames)
            return failed, approval, final_frames
        finally:
            if pending is not None:
                pending.cancel()
                with suppress(asyncio.CancelledError, StopAsyncIteration):
                    await pending
            producer.cancel()
            await asyncio.gather(producer, return_exceptions=True)

    async def _execute(self, run: dict[str, Any]) -> None:
        with error_scope(
            request=execution_request_id(run.get("request_key"), run.get("request_json", "{}")),
            thread=run["thread_id"],
        ):
            await self._execute_scoped(run)

    async def _execute_scoped(self, run: dict[str, Any]) -> None:
        active = ActiveExecution(self, run)
        context = current_execution.set(active)
        usage_context = execution_run_id.set(run["run_id"])
        commands = asyncio.create_task(self._commands(active))
        reported: BaseException | None = None
        try:
            decision = run["checkpoint_decision"] if "checkpoint_resume" in run else None
            if self.node_channel is not None and run.get("guarded_claim"):
                await self.node_channel.request("begin", run_id=run["run_id"], token=run["token"])
            while True:
                await active.check()
                failed, approval, final_frames = await self._stream(active, decision, commands)
                run.pop("checkpoint_resume", None)
                state = await active.state()
                if commands.done():
                    await commands
                if state == "cancel_requested":
                    await self._transition(active, "cancelled", final_frames=final_frames)
                    break
                if approval and not failed:
                    await self._transition(
                        active,
                        "awaiting_approval",
                        approval_id=approval,
                        final_frames=final_frames,
                    )
                    self._paused.add(run["run_id"])
                    try:
                        decision = await self._wait_approval(active, commands)
                    finally:
                        self._paused.discard(run["run_id"])
                    if decision is None:
                        break
                    continue
                await self._transition(
                    active,
                    "failed" if failed else "completed",
                    final_frames=final_frames,
                )
                break
        except BaseException as exc:
            # Exceptions/cancellation can happen after external writes. Never infer
            # failure or release occupancy from a lost coroutine alone.
            reported = exc
            failure = {"request_id": request_id.get()}
            if isinstance(exc, Exception):
                log_exception(
                    logger,
                    f"Execution interrupted; result remains unknown run={run['run_id']}",
                    exc,
                )
                _, reason = public_stream_error(exc, model_context=False)
                if reason != "stream_errors.failed":
                    failure["reason"] = reason
            else:
                logger.warning(
                    "execution interrupted; result remains unknown run=%s",
                    run["run_id"],
                    exc_info=True,
                )
            with suppress(Exception):
                await self._transition(active, "unknown", failure=failure)
        finally:
            commands.cancel()
            try:
                await commands
            except (asyncio.CancelledError, ExecutionConflict):
                pass
            except Exception as exc:
                if exc is not reported:
                    log_exception(logger, "Execution command reader failed", exc)
            current_execution.reset(context)
            execution_run_id.reset(usage_context)
            if self.human_admissions is not None:
                self.human_admissions.forget(run["run_id"])

    async def _wait_approval(
        self, active: ActiveExecution, commands: asyncio.Task[None]
    ) -> dict[str, Any] | None:
        while True:
            if commands.done():
                await commands
            if await active.state() == "cancel_requested":
                await self._transition(active, "cancelled")
                return None
            for command in await active.pending_commands():
                if command["kind"] == "approval":
                    if len(self._active) - len(self._paused) >= self.capacity:
                        continue
                    try:
                        await active.acknowledge(command["command_key"])
                    except ExecutionConflict as exc:
                        if str(exc) == "execution_capacity_exceeded":
                            continue
                        raise
                    return cast(dict[str, Any], command["payload"])
            await asyncio.sleep(0.2)

    async def replay(self, run: str, *, user: int, after: int = 0) -> AsyncIterator[dict[str, Any]]:
        while True:
            row = await self.io.run(self.repo.get, run, user=user)
            if row is None:
                raise ExecutionConflict("execution_not_found")
            events = await self.io.run(self.repo.events, run, user=user, after=after)
            for event in events:
                after = event["seq"]
                yield event
            if after >= row["event_seq"] and (
                row["state"] in TERMINAL | {"unknown"}
                or (row["state"] == "awaiting_approval" and row["approval_id"] is not None)
            ):
                return
            if not events:
                await asyncio.sleep(0.1)

    async def chat_history(
        self, principal: CanonicalAuthenticatedRequest, agent: str, thread: str, before: str | None
    ) -> AsyncIterator[dict[str, Any]]:
        """Project visible dashboard text through the stored event watermark without waiting on a run."""
        admissions = self.human_admissions
        if admissions is None:
            raise ExecutionConflict("current_human_admission_required")
        ids, older = await admissions.chat_page(principal, agent, thread, before)
        for run_id in ids:
            run = await admissions.original_actor(run_id, principal)
            if run["agent_id"] != agent or run["thread_id"] != thread:
                raise ExecutionConflict("original_request_selection_changed")
            request = json.loads(run["request_json"])["request"]
            yield {
                "type": "history_turn",
                "execution_id": run_id,
                "thread_id": thread,
                "question": request.get("text") or "",
                "state": run["state"],
                "event_seq": run["event_seq"],
            }
            after = 0
            while after < run["event_seq"]:
                events = await self.io.run(
                    self.repo.events, run_id, user=run["user_id"], after=after
                )
                if not events:
                    raise ExecutionConflict("original_chat_events_unavailable")
                await admissions.original_actor(run_id, principal)
                for event in events:
                    if after == run["event_seq"]:
                        break
                    if event["seq"] != after + 1:
                        raise ExecutionConflict("original_chat_events_unavailable")
                    after = event["seq"]
                    content = "".join(
                        frame["content"]
                        for frame in public_frames(event, run=run_id, thread=thread)
                        if frame.get("type") == "token" and isinstance(frame.get("content"), str)
                    )
                    if content:
                        yield {
                            "type": "history_text",
                            "thread_id": thread,
                            "execution_id": run_id,
                            "content": content,
                        }
        yield {"type": "history_end", "thread_id": thread, "before": older}

    async def close(self, *, grace: float = 10) -> None:
        self._accepting = False
        with suppress(Exception):
            if self.node_channel is not None:
                await self.node_channel.request("drain")
            else:
                await self.io.run(self.repo.drain, self.node, self.incarnation)
        if self._active:
            _, pending = await asyncio.wait(list(self._active.values()), timeout=grace)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        for task in self._loops:
            task.cancel()
        await asyncio.gather(*self._loops, return_exceptions=True)
        if self.node_channel is not None:
            await self.node_channel.close()
        await self.notifications.close()
        if self.human_admissions is not None:
            self.human_admissions.clear()
        await self.io.drain()
