"""Recognize a durable, isolated LangChain approval before re-entering its node."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import AsyncGenerator, Awaitable, Callable
from importlib.metadata import version
from typing import Any

from langchain.agents.middleware import HumanInTheLoopMiddleware
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langgraph._internal._runnable import RunnableCallable
from moss_harness.protocols.langgraph import LangGraphProtocol

from octop.infra.db.repos.execution import ExecutionConflict


def _digest(value: Any) -> str:
    def encode(obj: Any) -> Any:
        if isinstance(obj, BaseMessage):
            return obj.model_dump(mode="json")
        raise TypeError("unsupported checkpoint value")

    data = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False, default=encode)
    return hashlib.sha256(data.encode()).hexdigest()


def eligible(run: dict[str, Any], request: dict[str, Any]) -> bool:
    turn = request.get("request")
    return (
        run["operation"] == "chat"
        and "canonical_actor" not in request
        and request.get("mode") == "harness"
        and isinstance(turn, dict)
        and set(turn) <= {"messages", "user", "thread_id"}
        and turn.get("user") == str(run["user_id"])
        and turn.get("thread_id") == run["thread_id"]
    )


def run_metadata(run: dict[str, Any]) -> dict[str, str]:
    return {
        "run_id": run["run_id"],
        "mosswork_execution_binding": _digest(
            [
                run[key]
                for key in (
                    "user_id",
                    "agent_id",
                    "thread_id",
                    "operation",
                    "request_key",
                    "request_json",
                )
            ]
        ),
    }


def _approval_policy(graph: Any, task: Any, call: Any) -> dict[str, Any] | None:
    bound = graph.nodes[task.name].bound
    gate = getattr(getattr(bound, "afunc", None), "__self__", None)
    if (
        type(bound) is not RunnableCallable
        or type(gate) is not HumanInTheLoopMiddleware
        or getattr(bound.afunc, "__func__", None) is not HumanInTheLoopMiddleware.aafter_model
        or bound.func != gate.after_model
    ):
        return None
    policy = gate.interrupt_on.get(call["name"])
    if not policy or policy.get("when") is not None or callable(policy.get("description")):
        return None
    return dict(policy)


async def inspect_pause(graph: Any, run: dict[str, Any], revision: Any) -> dict[str, Any] | None:
    """Return a comparison record only for the audited top-level single-action boundary."""
    if (version("langgraph"), version("langchain")) != (
        "1.2.11",
        "1.4.2",
    ) or not graph.checkpointer:
        return None
    config = {"configurable": {"thread_id": run["thread_id"], "checkpoint_ns": ""}}
    saved = await graph.checkpointer.aget_tuple(config)
    if not saved or any(
        saved.metadata.get(key) != value for key, value in run_metadata(run).items()
    ):
        return None
    checkpoint = saved.checkpoint
    if saved.config["configurable"] != {
        **config["configurable"],
        "checkpoint_id": checkpoint["id"],
    }:
        return None
    snapshot = await graph.aget_state(saved.config)
    if len(snapshot.tasks) != 1:
        return None
    task = snapshot.tasks[0]
    if (
        snapshot.next != (task.name,)
        or task.path != ("__pregel_pull", task.name)
        or task.state is not None
        or task.error
        or task.result is not None
        or len(task.interrupts) != 1
        or saved.pending_writes != [(task.id, "__interrupt__", list(task.interrupts))]
    ):
        return None
    pause = task.interrupts[0]
    messages = snapshot.values.get("messages") or []
    if not messages or type(messages[-1]) is not AIMessage or len(messages[-1].tool_calls) != 1:
        return None
    call = messages[-1].tool_calls[0]
    operation_id = call.get("id")
    if any(
        (isinstance(message, ToolMessage) and message.tool_call_id == call.get("id"))
        or (
            isinstance(message, AIMessage)
            and any(previous.get("id") == call.get("id") for previous in message.tool_calls)
        )
        for message in messages[:-1]
    ):
        return None
    if (
        not isinstance(operation_id, str)
        or not 0 < len(operation_id) <= 256
        or not isinstance(pause.value, dict)
        or not re.fullmatch(r"[0-9a-f]{32}", pause.id)
    ):
        return None
    actions = pause.value.get("action_requests") or []
    reviews = pause.value.get("review_configs")
    if len(actions) != 1 or not isinstance(actions[0], dict):
        return None
    action = actions[0]
    from octop.infra.agents.middleware.credential_dialog import ACTION, CredentialDialogMiddleware
    from octop.infra.utils.asyncio import offload

    bound = graph.nodes[task.name].bound
    gate = getattr(getattr(bound, "afunc", None), "__self__", None)
    policy: dict[str, Any] | None
    if (
        type(bound) is RunnableCallable
        and type(gate) is CredentialDialogMiddleware
        and getattr(bound.afunc, "__func__", None) is CredentialDialogMiddleware.aafter_model
        and action.get("name") == ACTION
    ):
        args = action.get("args")
        if not isinstance(args, dict) or set(args) != {"request_id"}:
            return None
        row = await offload(gate.dialog.repo.get, args["request_id"], run["user_id"])
        if (
            not row
            or row["agent_id"] != run["agent_id"]
            or row["thread_id"] != run["thread_id"]
            or row["scope_key"] != "run:" + run["run_id"]
            or row["call_id"] != operation_id
        ):
            return None
        policy = {"allowed_decisions": ["respond", "reject"], "digest": row["digest"]}
    else:
        policy = _approval_policy(graph, task, call)
        if not policy or (action.get("name"), action.get("args")) != (call["name"], call["args"]):
            return None
    if reviews != [
        {"action_name": action["name"], "allowed_decisions": policy["allowed_decisions"]}
    ]:
        return None
    try:
        digest = _digest(
            [
                checkpoint,
                snapshot.values,
                saved.metadata,
                task.id,
                pause.value,
                policy,
                graph.get_graph().to_json(),
                revision,
            ]
        )
    except (TypeError, ValueError):
        return None
    return {
        "approval_id": pause.id,
        "checkpoint_id": checkpoint["id"],
        "operation_id": call["id"],
        "digest": digest,
        "request_digest": _digest(pause.value),
        "allowed": policy["allowed_decisions"],
    }


def matches_request(seal: dict[str, Any], frame: dict[str, Any]) -> bool:
    return bool(seal["request_digest"] == _digest(frame.get("request")))


async def resume_pause(
    graph: Any,
    run: dict[str, Any],
    revision: Any,
    decision: dict[str, Any],
    config: dict[str, Any],
    authorize: Callable[[], Awaitable[None]],
) -> AsyncGenerator[dict[str, Any], None]:
    seal = run["checkpoint_resume"]
    if await inspect_pause(graph, run, revision) != seal:
        raise ExecutionConflict("checkpoint_changed")
    decisions = decision["decisions"]
    if (
        decision.get("approval_id") != seal["approval_id"]
        or len(decisions) != 1
        or decisions[0].get("type") not in set(seal["allowed"]) & {"respond", "reject", "approve"}
    ):
        raise ExecutionConflict("approval_not_pending")
    config = {
        **config,
        "metadata": run_metadata(run),
        "configurable": {
            **config.get("configurable", {}),
            "thread_id": run["thread_id"],
            "checkpoint_ns": "",
            "checkpoint_id": seal["checkpoint_id"],
        },
    }
    await authorize()
    stream = LangGraphProtocol(graph=graph).resume_stream(
        run["thread_id"], decisions, config, durability="sync"
    )
    try:
        async for frame in stream:
            yield frame
    finally:
        await stream.aclose()
