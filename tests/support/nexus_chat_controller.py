"""Controller IPC fixture. No network, real credentials or external model calls."""

import json
import sys
import uuid
from collections import deque
from pathlib import Path


def emit(**fields):
    print(json.dumps(fields), flush=True)


def result(request, value=""):
    emit(type="result", id=request["id"], payload=value)


assert json.loads(input()) == {"type": "capabilities"}
emit(
    type="capabilities",
    version=1,
    operations=[
        "call",
        "session.open",
        "session.send",
        "session.receive",
        "session.close",
        "egress.assert",
    ],
)
boot = json.loads(input())
root = Path(boot["config"]["tls"]["ca"]).parent
cohost = json.loads((root / "nexus.json").read_text()).get("runtime") == "cohost"
assert boot["ownerId"] == "private-owner"
assert boot["config"]["endpoint"] == "node.invalid:443"
emit(type="ready", version=1)
agent = "remote-engine"
endpoint = {
    "protocol": "acp-mailbox/1",
    "channel_id": uuid.uuid4().hex,
    "agent": agent,
    "controller": "delegated",
    "transcript": "/conversations/" + uuid.uuid4().hex + "/transcript",
}
process = {
    "session_id": uuid.uuid4().hex,
    "session_endpoint": endpoint,
    "workspace_path": "/proc/123/workspace/",
}
fault = (root / "fault").read_text() if (root / "fault").exists() else ""
incoming = deque()
poll = None
durable = None
pending = None


def record(value):
    with (root / "calls").open("a") as log:
        print(value, file=log)


def reply(ident, response):
    incoming.append({"jsonrpc": "2.0", "id": ident, "result": response})


def token(body):
    incoming.append(
        {
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": durable,
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": body},
                },
            },
        }
    )


for line in sys.stdin:
    request = json.loads(line)
    payload = request["payload"]
    if request["type"] == "call":
        args = json.loads(payload)
        if request["method"] == "managed_agent.start_session_v1":
            assert (
                ("managed_child" not in args if cohost else args["managed_child"] is True)
                and args["agent_id"] == agent
                and args["model"] == "test-model"
            )
            resume = args.get("resume_session_id")
            if cohost:
                (repo,) = args["repos"]
                assert repo["alias"] == "workspace"
                assert repo["host_path"].startswith(f"/agents/{agent}/workspaces/")
                record("project " + repo["host_path"])
                process["durable_session_id"] = (
                    "elsewhere" if fault == "resume" else resume or uuid.uuid4().hex
                )
            else:
                assert "repos" not in args
            record("start " + (resume or "-"))
            result(request, json.dumps(process))
        elif request["method"] == "managed_agent.get_session_v1":
            assert args["session_id"] == process["session_id"]
            state = dict(
                process,
                agent_id=agent,
                owner_id=boot["ownerId"],
                model="test-model",
                prepared_resume_session_id=None if cohost else resume,
                durable_session_id=durable or process.get("durable_session_id"),
                state="ready" if durable or cohost else "warming_up",
            )
            if fault == "owner":
                state["owner_id"] = "someone-else"
            if fault == "generation" and durable:
                state["session_endpoint"] = dict(endpoint, channel_id="changed")
            if fault == "durable" and durable:
                state["durable_session_id"] = "foreign"
            if fault == "resume" and resume and not cohost:
                state["prepared_resume_session_id"] = "elsewhere"
            result(request, json.dumps(state))
        elif request["method"] == "managed_agent.cancel_v2":
            assert args == {
                "session_id": process["session_id"],
                "channel_id": endpoint["channel_id"],
            }
            record("release")
            result(request, json.dumps({"cancelled": True}))
        else:
            raise AssertionError(request["method"])
    elif request["type"] == "egress":
        assert request["modelMount"] == "/model"
        assert json.loads(payload)["revision"] == 1
        if fault == "policy-swap":
            (root / "egress-policy.json").write_text(json.dumps({"revision": 2}))
        if fault == "profile-swap":
            (root / "ca.pem").write_text("different issuer")
        if fault == "policy":
            emit(type="error", id=request["id"], code="EGRESS_NOT_READY", isOutcomeUncertain=False)
        else:
            result(request)
    elif request["operation"] == "receive":
        assert poll is None
        poll = request
    elif request["operation"] == "open":
        assert json.loads(payload) == endpoint
        result(request)
    elif request["operation"] == "close":
        record("closed")
        result(request)
    else:
        assert request["operation"] == "send"
        frame = json.loads(payload)
        method = frame.get("method", "response")
        params = frame.get("params", {})
        record(method)
        result(request)
        if method == "response":
            assert frame["id"] == "review"
            assert frame["result"] == {"outcome": {"outcome": "selected", "optionId": "allow_once"}}
            token("approved")
            reply(pending, {"stopReason": "end_turn"})
        elif method == "initialize":
            reply(
                frame["id"],
                {
                    "protocolVersion": 1,
                    "agentInfo": {"name": "scode", "version": "1"},
                    "agentCapabilities": {"loadSession": True},
                },
            )
        elif method in ("session/new", "session/load"):
            assert params["cwd"] == (repo["host_path"] if cohost else "/isolated/workspace")
            assert (method == "session/load") == bool(resume)
            assert params.get("sessionId") == resume
            durable = resume or process.get("durable_session_id") or uuid.uuid4().hex
            if fault == "substitute-first":
                # Even agreeing SDK and ACP readbacks cannot replace the ID
                # that the in-process provider allocated at start.
                durable = "replaced"
            reply(frame["id"], {"sessionId": durable})
        elif method == "session/prompt":
            assert params["sessionId"] == durable
            if fault == "lost":
                sys.exit(0)
            text = params["prompt"][0]["text"]
            pending = frame["id"]
            token("Remote ")
            if text == "review":
                incoming.append(
                    {
                        "jsonrpc": "2.0",
                        "id": "review",
                        "method": "session/request_permission",
                        "params": {
                            "sessionId": durable,
                            "toolCall": {
                                "toolCallId": "one",
                                "title": "Shell",
                                "rawInput": "uname -m",
                            },
                            "options": [{"optionId": "allow_once", "kind": "allow_once"}],
                        },
                    }
                )
            elif text != "wait":
                token(text)
                reply(pending, {"stopReason": "end_turn"})
        elif method == "session/cancel":
            assert params["sessionId"] == durable and pending
            reply(pending, {"stopReason": "cancelled"})
        else:
            raise AssertionError(method)
    if incoming and poll:
        result(poll, json.dumps(incoming.popleft()))
        poll = None
