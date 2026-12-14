"""Official ACP sockets with explicit native and authority fixtures, not production acceptance."""

import asyncio
import copy

import pytest
from acp.exceptions import RequestError
from tests.unit.infra.native_host.test_acp import BINDING, wire
from tests.unit.infra.native_host.test_input_delivery import InputPeer, item, state

from octop.infra.native_host.acp import AcpOutcomeUnknown, AcpRequestCancelled, AcpRequestFailed
from octop.infra.native_host.context import HostUnavailable
from octop.infra.native_host.inputs import NativeInteractionSource

METHOD = "_sudocode/session/interactions"
UPDATE = "_sudocode/session/interactions_update"
IDENTITY = "23ccfc6b-7670-418c-aa5f-33652d2c8dc3"
DECISION = {"kind": "answers", "answers": [{"id": "colour", "value": "blue", "label": "Blue"}]}
PLAN = "## Exact plan\n\nKeep `x < y` and whitespace.\n"


def snapshot(revision=1, *, resolved=False):
    return {
        "session_id": BINDING.native.durable_session_id,
        "revision": revision,
        "requests": [
            {
                "id": IDENTITY,
                "source": "original-tool-call",
                "revision": revision,
                "created_at_ms": 1000,
                "updated_at_ms": 1000 + revision,
                "origin": {"kind": "conversation"},
                "request": {
                    "kind": "question",
                    "request": {
                        "presentation": {"PlanReview": {"plan_file": "plan.md"}},
                        "title": "Review",
                        "description": {"Markdown": PLAN},
                        "fields": [],
                    },
                },
                "status": "resolved" if resolved else "pending",
                "reply": copy.deepcopy(DECISION) if resolved else None,
            }
        ],
    }


class InteractionPeer(InputPeer):
    def __init__(self):
        super().__init__()
        self.initialized["_meta"]["sudocode"]["interactions"] = {"version": 1, "experimental": True}
        self.reply_entered = asyncio.Event()
        self.release_reply = asyncio.Event()
        self.release_reply.set()
        self.reply_error = None
        self.resume_answer = False
        self.resume_on_configure = False
        self.answer_context = []
        self.current = snapshot()

    async def interaction_update(self, value):
        self.current = copy.deepcopy(value)
        await self.connection.send_notification(
            UPDATE, {"sessionId": BINDING.native.durable_session_id, "snapshot": value}
        )

    async def receive(self, method, params, notification):
        if method != METHOD:
            return await super().receive(method, params, notification)
        self.calls.append((method, copy.deepcopy(params)))
        assert params["sessionId"] == BINDING.native.durable_session_id
        action = params["action"]
        if action == "snapshot":
            return self.current
        if action == "configure":
            assert params == {
                "sessionId": BINDING.native.durable_session_id,
                "action": "configure",
                "enabled": True,
            }
            if self.resume_on_configure:
                await self.resume_interaction_input()
        if action == "reply":
            self.reply_entered.set()
            await self.release_reply.wait()
            if self.reply_error:
                raise self.reply_error
            if self.resume_answer:
                await self.resume_interaction_input()
            result = snapshot(2, resolved=True)
            await self.interaction_update(result)
            # A later wire update must not be rolled back by this older RPC result.
            await self.interaction_update({**snapshot(3), "requests": []})
            return result
        if action == "result":
            return {
                "request_id": IDENTITY,
                "status": "delivered",
                "execution": {"state": "finished", "sha256": "a" * 64},
                "result": {"output": "original result"},
            }
        result = snapshot()
        await self.interaction_update(result)
        return result

    async def resume_interaction_input(self):
        client_id = f"interaction:{IDENTITY}:2"
        pending = item(91, client_id, "queue")
        pending["source"] = {"interaction": {"id": IDENTITY, "revision": 2}}
        await self.update({"kind": "state", "state": state(1, pending=[pending])})
        pending["delivery"] = "steer"
        await self.update(
            {"kind": "state", "state": state(2, active=91, running=True, pending=[pending])}
        )
        self.answer_context.append(
            await self.connection.send_request(
                "_sudocode/session/host_context", {"sessionId": BINDING.native.durable_session_id}
            )
        )
        await self.update({"kind": "committed", "clientId": client_id, "source": pending["source"]})
        await self.update({"kind": "state", "state": state(3)})


async def test_pending_reply_leaves_chat_and_stop_usable_and_preserves_exact_decision():
    peer = InteractionPeer()
    peer.release_reply.clear()
    async with wire(peer) as (_, authority, _, _, _, attach):
        session = await attach()
        configured = await session.enable_interactions()
        assert configured.requests[0].request.request["description"]["Markdown"] == PLAN
        decision = copy.deepcopy(DECISION)
        answer = asyncio.create_task(session.reply_interaction(IDENTITY, 1, decision))
        await peer.reply_entered.wait()
        refreshing = asyncio.Event()

        async def refresh():
            refreshing.set()
            return await session.enable_interactions()

        refresh_task = asyncio.create_task(refresh())
        await refreshing.wait()
        decision["answers"][0]["value"] = "mutated after dispatch"
        peer.expected_content = [{"type": "text", "text": "continue independent work"}]
        accepted = await session.submit_input(
            "original-client", "continue independent work", delivery="queue"
        )
        assert accepted.native_id == 71 and not answer.done()
        await session.cancel()
        await peer.cancelled.wait()
        peer.release_reply.set()
        result = await answer
        assert result.requests[0].status == "resolved"
        assert (await refresh_task).revision == 3
        replies = [
            params
            for method, params in peer.calls
            if method == METHOD and params["action"] == "reply"
        ]
        assert replies == [
            {
                "sessionId": session.session_id,
                "action": "reply",
                "interaction_id": IDENTITY,
                "revision": 1,
                "reply": DECISION,
            }
        ]
        assert ("session_interaction_reply", "registered-execution") in authority.operations
        assert all(method != "session/prompt" for method, _ in peer.calls)


async def test_answer_context_uses_engine_receipt_before_reply_returns_and_preserves_newer_snapshot():
    peer = InteractionPeer()
    peer.resume_answer = True
    seen = []
    delivered = asyncio.Event()
    async with wire(peer) as (_, _, _, _, updates, attach):
        session = None

        async def context(_):
            evidence = session.context_input()
            seen.append(evidence)
            return "context for the original interaction input"

        async def on_update(method, value):
            updates.append((method, value))
            if method == UPDATE and value["revision"] == 3:
                delivered.set()

        session = await attach(resolve_context=context, on_update=on_update)
        await session.enable_interactions()
        result = await session.reply_interaction(IDENTITY, 1, DECISION)
        await delivered.wait()
        assert len(seen) == 1 and seen[0].turn_id == 91
        assert seen[0].inputs[0].source == NativeInteractionSource(IDENTITY, 2)
        assert seen[0].inputs[0].client_id == f"interaction:{IDENTITY}:2"
        assert peer.answer_context == [
            {"appendSystemPrompt": "context for the original interaction input"}
        ]
        assert result.revision == 2
        assert [value["revision"] for method, value in updates if method == UPDATE][-1] == 3
        assert peer.lifecycle_updates[0]["source"] == {
            "interaction": {"id": IDENTITY, "revision": 2}
        }


async def test_configuration_observes_restored_answers_without_earlier_input_controls():
    peer = InteractionPeer()
    peer.resume_on_configure = True
    seen = []
    async with wire(peer) as (*_, attach):
        session = None

        async def context(_):
            seen.append(session.context_input())
            return "context for the restored answer"

        session = await attach(resolve_context=context)
        await session.enable_interactions()
        assert [method for method, _ in peer.calls] == ["initialize", "session/load", METHOD]
        assert seen[0].inputs[0].source == NativeInteractionSource(IDENTITY, 2)
        assert peer.answer_context == [{"appendSystemPrompt": "context for the restored answer"}]


async def test_stale_reply_is_rejected_without_disabling_unrelated_chat():
    peer = InteractionPeer()
    peer.reply_error = RequestError(-32602, "stale interaction revision")
    async with wire(peer) as (*_, attach):
        session = await attach()
        await session.enable_interactions()
        with pytest.raises(AcpRequestFailed) as failed:
            await session.reply_interaction(IDENTITY, 1, DECISION)
        assert failed.value.receipt.outcome == "rejected"
        assert failed.value.receipt.request_id is not None
        peer.expected_content = [{"type": "text", "text": "continue"}]
        accepted = await session.submit_input("original-client", "continue", delivery="queue")
        assert accepted.native_id == 71


async def test_reselecting_interactions_reads_without_reconfiguring():
    async with wire(InteractionPeer()) as (peer, *_, attach):
        session = await attach()
        first = await session.enable_interactions()
        assert await session.enable_interactions() == first
        assert [params["action"] for method, params in peer.calls if method == METHOD] == [
            "configure",
            "snapshot",
        ]


async def test_first_native_chat_input_preserves_its_original_delivery_mode():
    async with wire(InteractionPeer()) as (peer, *_, attach):
        session = await attach()
        peer.expected_content = [{"type": "text", "text": "ordinary chat"}]
        await session.submit_input("original-client", "ordinary chat", delivery="queue")
        with pytest.raises(HostUnavailable, match="before the first chat input"):
            await session.enable_interactions()
        assert all(method != METHOD for method, _ in peer.calls)


@pytest.mark.parametrize("missing", ["capability", "recorder", "wrong_version"])
async def test_missing_interaction_contract_refuses_before_input_or_configuration(missing):
    peer = InteractionPeer()
    if missing == "capability":
        del peer.initialized["_meta"]["sudocode"]["interactions"]
    elif missing == "wrong_version":
        peer.initialized["_meta"]["sudocode"]["interactions"]["version"] = True
    async with wire(peer) as (*_, attach):
        session = await attach(**({"on_input_lifecycle": None} if missing == "recorder" else {}))
        with pytest.raises(HostUnavailable):
            await session.enable_interactions()
        assert [name for name, _ in peer.calls] == ["initialize", "session/load"]


async def test_revoked_reply_grant_never_sends_a_decision():
    async with wire(InteractionPeer()) as (peer, authority, _, _, _, attach):
        session = await attach()
        await session.enable_interactions()
        authority.denied = True
        with pytest.raises(AcpRequestFailed) as failed:
            await session.reply_interaction(IDENTITY, 1, DECISION)
        assert failed.value.receipt.outcome == "refused"
        assert all(params.get("action") != "reply" for _, params in peer.calls)


async def test_configure_requires_snapshot_read_before_changing_input_mode(monkeypatch):
    async with wire(InteractionPeer()) as (peer, authority, _, _, _, attach):
        session = await attach()
        authorize = authority.authorize

        async def without_read(principal, binding, operation, resource_ref):
            if operation == "session_interaction_read":
                raise PermissionError
            await authorize(principal, binding, operation, resource_ref)

        monkeypatch.setattr(authority, "authorize", without_read)
        with pytest.raises(AcpRequestFailed) as failed:
            await session.enable_interactions()
        assert failed.value.receipt.outcome == "refused"
        assert all(method != METHOD for method, _ in peer.calls)
        assert await session.prompt("ordinary chat") == {"stopReason": "end_turn"}


async def test_queued_update_rechecks_read_grant_without_interrupting_chat(monkeypatch):
    peer = InteractionPeer()
    entered, release, denied = (asyncio.Event() for _ in range(3))
    async with wire(peer) as (_, authority, _, _, updates, attach):

        async def sink(method, value):
            if method == UPDATE and value["revision"] == 2:
                entered.set()
                await release.wait()
            updates.append((method, value))

        session = await attach(on_update=sink)
        await session.enable_interactions()
        await peer.interaction_update(snapshot(2))
        await entered.wait()
        await peer.interaction_update(snapshot(3))
        authorize = authority.authorize

        async def without_read(principal, binding, operation, resource_ref):
            if operation == "session_interaction_read":
                denied.set()
                raise PermissionError
            await authorize(principal, binding, operation, resource_ref)

        monkeypatch.setattr(authority, "authorize", without_read)
        release.set()
        await denied.wait()
        with pytest.raises(AcpRequestFailed) as failed:
            await session.reply_interaction(IDENTITY, 3, DECISION)
        assert failed.value.receipt.outcome == "refused"
        assert all(params.get("action") != "reply" for _, params in peer.calls)
        peer.expected_content = [{"type": "text", "text": "ordinary chat"}]
        assert (
            await session.submit_input("original-client", "ordinary chat", delivery="queue")
        ).native_id == 71
        assert [value["revision"] for method, value in updates if method == UPDATE][-1] == 2


async def test_revocation_after_dispatch_retains_uncertainty_and_never_retries():
    peer = InteractionPeer()
    peer.release_reply.clear()
    async with wire(peer) as (_, authority, _, _, _, attach):
        session = await attach()
        await session.enable_interactions()
        answer = asyncio.create_task(session.reply_interaction(IDENTITY, 1, DECISION))
        await peer.reply_entered.wait()
        authority.denied = True
        peer.release_reply.set()
        with pytest.raises(AcpOutcomeUnknown) as failed:
            await answer
        assert failed.value.receipt.request_id is not None
        with pytest.raises(HostUnavailable):
            await session.reply_interaction(IDENTITY, 1, DECISION)
        assert sum(params.get("action") == "reply" for _, params in peer.calls) == 1


@pytest.mark.parametrize("change", ["session", "revision", "duplicate"])
async def test_invalid_engine_interaction_update_withdraws_the_connection(change):
    peer = InteractionPeer()
    arrived = asyncio.Event()
    async with wire(peer) as (*_, attach):

        def observed(event):
            if event.message.get("method") == UPDATE:
                arrived.set()

        session = await attach(observers=[observed])
        await session.enable_interactions()
        arrived.clear()
        value = snapshot()
        if change == "session":
            value["session_id"] = "foreign"
        elif change == "revision":
            value["revision"] = 0
        else:
            value["requests"].append(copy.deepcopy(value["requests"][0]))
        await peer.interaction_update(value)
        await arrived.wait()
        with pytest.raises(HostUnavailable):
            await session.interaction_snapshot()


async def test_native_execution_result_retains_its_original_request():
    async with wire(InteractionPeer()) as (*_, attach):
        session = await attach()
        await session.enable_interactions()
        result = await session.interaction_result(IDENTITY)
        assert result.request_id == IDENTITY
        assert result.status == "delivered"
        assert result.result == {"output": "original result"}


async def test_cancelled_reply_keeps_original_uncertain_receipt_without_replay():
    peer = InteractionPeer()
    peer.release_reply.clear()
    async with wire(peer) as (*_, attach):
        session = await attach()
        await session.enable_interactions()
        answer = asyncio.create_task(session.reply_interaction(IDENTITY, 1, DECISION))
        await peer.reply_entered.wait()
        answer.cancel()
        with pytest.raises(AcpRequestCancelled) as cancelled:
            await answer
        assert cancelled.value.receipt.outcome == "unknown"
        assert cancelled.value.receipt.request_id is not None
        original = cancelled.value.receipt.interaction_decision
        assert original.interaction_id == IDENTITY and original.revision == 1
        assert original.reply.model_dump(mode="json") == DECISION
        with pytest.raises(HostUnavailable):
            await session.reply_interaction(IDENTITY, 1, DECISION)
        assert sum(params.get("action") == "reply" for _, params in peer.calls) == 1


@pytest.mark.parametrize("invalid", ["unselected", "client", "boolean_revision", "uuid"])
async def test_bad_interaction_input_cannot_supply_execution_context(invalid):
    peer = InteractionPeer()
    pending = item(71, f"interaction:{IDENTITY}:2")
    pending["source"] = {"interaction": {"id": IDENTITY, "revision": 2}}
    if invalid == "client":
        pending["clientId"] = "unrelated-human-input"
    elif invalid == "boolean_revision":
        pending["source"]["interaction"]["revision"] = True
    elif invalid == "uuid":
        pending["source"]["interaction"]["id"] = "not-an-interaction-id"
    peer.bad_state = {"pending": [pending]}
    observed = []
    async with wire(peer) as (*_, attach):

        async def context(_):
            observed.append("context must not be supplied")
            return "unrelated context"

        session = await attach(resolve_context=context)
        if invalid != "unselected":
            await session.enable_interactions()
        peer.expected_content = [{"type": "text", "text": "continue"}]
        with pytest.raises(AcpRequestFailed):
            await session.submit_input("original-client", "continue", delivery="queue")
        assert observed == []


async def test_delayed_notification_handler_does_not_publish_an_older_snapshot(monkeypatch):
    peer = InteractionPeer()
    entered, release, delivered = (asyncio.Event() for _ in range(3))
    async with wire(peer) as (_, _, host, _, updates, attach):

        async def on_update(method, value):
            updates.append((method, value))
            if method == UPDATE and value["revision"] == 3:
                delivered.set()

        session = await attach(on_update=on_update)
        await session.enable_interactions()
        original = host.check_current

        async def delayed(*, preparing_load=False):
            if not entered.is_set():
                entered.set()
                await release.wait()
            await original(preparing_load=preparing_load)

        monkeypatch.setattr(host, "check_current", delayed)
        await peer.interaction_update(snapshot(2, resolved=True))
        await entered.wait()
        await peer.interaction_update({**snapshot(3), "requests": []})
        await delivered.wait()
        release.set()
        # This round trip drains the previously queued handler without a timing sleep.
        await session.interaction_result(IDENTITY)
        revisions = [value["revision"] for method, value in updates if method == UPDATE]
        assert revisions[-1] == 3 and 2 not in revisions
