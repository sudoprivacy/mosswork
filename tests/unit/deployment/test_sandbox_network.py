"""Check the actual Compose model without starting services or using site credentials."""

import json
import os
import re
import runpy
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

ENTERPRISE = Path(__file__).resolve().parents[3] / "docker/enterprise"
KEY = "MOSSWORK_SANDBOX_NETWORK"


@pytest.mark.parametrize("initializer", [False, True])
def test_stop_check_runs_inside_previous_worker_image(monkeypatch, initializer):
    monkeypatch.setitem(sys.modules, "octop.infra.backend.sandbox_cleanup", None)
    children = runpy.run_path(str(ENTERPRISE / "offline/lifecycle_worker.py"))["children"]
    policy = "b" * 64
    labels = {
        "org.mosswork.node": "worker",
        "org.mosswork.incarnation": "generation",
        "mosswork.agent.id": "expert",
        "mosswork.isolation.policy": policy,
    }
    if initializer:
        labels["mosswork.sandbox.init"] = "1"
    child = SimpleNamespace(
        id="instance",
        name="mosswork_private_" + policy[:24] + ("_init" if initializer else ""),
        labels=labels,
        attrs={"Mounts": [{"Type": "volume", "Name": "mosswork_workspace_" + "a" * 24}]},
    )
    client = Mock()
    client.containers.list.return_value = [child]
    owner = {"mosswork.agent.id": "expert"}
    client.volumes.get.return_value.attrs = {"Labels": owner}
    assert children(client, "worker", "generation", "site") == [child]
    owner["mosswork.agent.id"] = "foreign"
    with pytest.raises(ValueError, match="workspace ownership"):
        children(client, "worker", "generation", "site")
    child.name = "different"
    with pytest.raises(ValueError, match="sandbox ownership"):
        children(client, "worker", "generation", "site")


@pytest.mark.skipif(not shutil.which("docker"), reason="requires Docker Compose v2")
@pytest.mark.parametrize(
    ("filename", "executors"),
    [
        ("compose.yml", {"mosswork"}),
        ("compose.release.yml", {"moss-server"}),
        ("compose.roles.yml", {"worker", "worker2", "worker3"}),
        ("compose.worker-host.yml", {"worker"}),
    ],
)
@pytest.mark.parametrize("mode", [None, "none", "bridge"])
def test_compose_network_only_on_executors(filename, executors, mode):
    source = ENTERPRISE / filename
    env = {k: v for k, v in os.environ.items() if not k.startswith(("MOSSWORK_", "COMPOSE_"))}
    for name in re.findall(r"\$\{([A-Z0-9_]+):\?", source.read_text()):
        env[name] = "test"
    env.update(
        MOSSWORK_DOCKER_GID="42",
        MOSSWORK_DATA_ROOT="/srv/test",
        MOSSWORK_NODE_BIND_IP="192.0.2.10",
        MOSSWORK_DOCKER_SOCKET="/var/run/docker.sock",
    )
    if mode:
        env[KEY] = mode
    compose = subprocess.run(
        ["docker", "compose", "version", "--short"], capture_output=True, text=True
    )
    if compose.returncode:
        pytest.skip("requires Docker Compose v2")
    version = re.match(r"v?(\d+)\.(\d+)", compose.stdout)
    if filename == "compose.roles.yml" and version and tuple(map(int, version.groups())) < (2, 20):
        pytest.skip("depends_on.required requires Compose 2.20 or later")
    result = subprocess.run(
        [
            "docker",
            "compose",
            "--profile",
            "three-workers",
            "-f",
            str(source),
            "config",
            "--format",
            "json",
        ],
        env=env,
        capture_output=True,
        text=True,
    )
    assert not result.returncode, result.stderr
    services = json.loads(result.stdout)["services"]
    assert {
        name for name, svc in services.items() if KEY in svc.get("environment", {})
    } == executors
    for name in executors:
        assert services[name]["environment"][KEY] == (mode or "none")
        assert services[name].get("network_mode") != "bridge"
