"""Private fixture deployment profile for the dashboard's Nexus controller."""

import json
import sys
from pathlib import Path


def write_nexus_profile(profile: Path, *, cohost: bool = False) -> None:
    profile.mkdir(parents=True)
    for file in ("ca.pem", "agent.pem", "agent-key.pem"):
        (profile / file).write_text("fixture")
    (profile / "egress-policy.json").write_text(json.dumps({"revision": 1}))
    (profile / "nexus.json").write_text(
        json.dumps(
            {
                "agent_id": "remote-engine",
                "owner_id": "private-owner",
                **({"runtime": "cohost"} if cohost else {}),
                "issuer_endpoint": "node.invalid:443",
                "server_name": "node.invalid",
                "model": "test-model",
                "model_mount": "/model",
                **({} if cohost else {"workspace": "/isolated/workspace"}),
                "node_executable": sys.executable,
                "controller_entry": str(
                    Path(__file__).with_name("nexus_chat_controller.py").resolve()
                ),
            }
        )
    )
