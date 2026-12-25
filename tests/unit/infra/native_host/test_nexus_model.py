"""The managed Deep Agent accepts only workspace roots of its own binding."""

import os
from pathlib import Path

import pytest

from octop.infra.native_host.nexus_model import validate_bootstrap


@pytest.fixture
def bootstrap(tmp_path):
    cwd = str(Path.cwd())
    connection = {"endpoint": "https://127.0.0.1:1234", "credentialDirectory": str(tmp_path)}
    profile = {
        "agent": "ops",
        "owner": "alice",
        "zone": "root",
        "connection": connection,
        "launch": {"cwd": cwd},
    }
    frame = {
        "kind": "nexus.managed-bootstrap.v1",
        "childOsPid": os.getpid(),
        "descriptor": {
            "pid": "42",
            "name": "ops",
            "owner_id": "alice",
            "zone_id": "root",
            "kind": "MANAGED",
            "state": "READY",
        },
        "connection": connection,
        "shellRoot": cwd,
        "authenticatedSenders": True,
    }
    return frame, profile


@pytest.mark.parametrize("root", ["/agents/ops/workspace", "/proc/42/workspace"])
def test_exact_agent_or_process_workspace(tmp_path, bootstrap, root):
    frame, profile = bootstrap
    assert validate_bootstrap({**frame, "workspaceVfsRoot": root}, profile) == tmp_path


@pytest.mark.parametrize(
    "root",
    [
        "/agents/other/workspace",
        "/proc/43/workspace",
        "/agents/ops/memory",
        "/agents/ops/workspace/..",
        "/agents/ops/workspace/other",
        "/",
    ],
)
def test_unbound_workspace_is_refused(bootstrap, root):
    frame, profile = bootstrap
    with pytest.raises(ValueError, match="workspace"):
        validate_bootstrap({**frame, "workspaceVfsRoot": root}, profile)
