"""Deterministic ACP process for local dashboard tests, no network/provider."""

import json
import os
import sys
from pathlib import Path

root = Path(os.environ["SUDO_CODE_CONFIG_HOME"])


def send(**fields):
    print(json.dumps({"jsonrpc": "2.0", **fields}), flush=True)


def token(session, text):
    send(
        method="session/update",
        params={
            "sessionId": session,
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": text},
            },
        },
    )


session = pending = None
for line in sys.stdin:
    req = json.loads(line)
    if req.get("id") == "approval":
        assert session and pending is not None
        if req["result"] == {"outcome": {"outcome": "cancelled"}}:
            token(session, "declined")
        else:
            outcome = req["result"]["outcome"]
            assert outcome["outcome"] == "selected"
            token(
                session,
                "approved once" if outcome["optionId"] == "allow_once" else outcome["optionId"],
            )
        send(id=pending, result={"stopReason": "end_turn"})
        continue
    method = req["method"]
    params = req["params"]
    with (root / "calls").open("a") as f:
        print(method, params.get("sessionId", "-"), file=f)
    if method == "initialize":
        send(
            id=req["id"],
            result={
                "protocolVersion": 1,
                "agentInfo": {"name": "scode", "version": "1"},
                "agentCapabilities": {"loadSession": True},
            },
        )
    elif method == "session/new":
        session = os.urandom(16).hex()
        token(session, "preparation only")
        send(id=req["id"], result={"sessionId": session})
    elif method == "session/load":
        session = params["sessionId"]
        if (root / "fail").exists():
            send(id=req["id"], error={"code": -32603, "message": "private fixture failure"})
        else:
            token(session, "history already recorded")
            send(id=req["id"], result={})
    elif method == "session/setPermissionMode":
        assert params == {"sessionId": session, "permissionMode": "prompt"}
        if (root / "no-policy").exists():
            send(id=req["id"], error={"code": -32601, "message": "Unsupported method"})
        else:
            send(id=req["id"], result={})
    elif method == "session/prompt":
        assert params["sessionId"] == session
        pending = req["id"]
        body = params["prompt"][0]["text"]
        if body in {"permission", "foreign", "persistent", "different"}:
            send(
                id="approval",
                method="session/request_permission",
                params={
                    "sessionId": "wrong" if body == "foreign" else session,
                    "toolCall": {
                        "title": "Shell",
                        "rawInput": "uname -s" if body == "different" else "uname -m",
                        "toolCallId": "one",
                    },
                    "options": [
                        {
                            "kind": "allow_always" if body == "persistent" else "allow_once",
                            "optionId": "allow_once",
                        },
                        {"kind": "allow_always", "optionId": "allow_always"},
                        {"kind": "reject_once", "optionId": "decline"},
                        {"kind": "reject_always", "optionId": "reject_always"},
                    ],
                },
            )
            continue
        if body == "wrong-session":
            token("unrelated", "foreign text")
            continue
        token(session, "Native ")
        if body == "wait":
            continue
        token(session, body)
        send(id=pending, result={"stopReason": "end_turn"})
    elif method == "session/cancel":
        assert session == params["sessionId"]
        send(id=pending, result={"stopReason": "cancelled"})
    else:
        raise AssertionError(method)
