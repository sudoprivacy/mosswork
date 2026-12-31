"""Only idle work containers of a retired Compose replica may be removed."""

from unittest.mock import Mock

import pytest
from docker.errors import DockerException, NotFound

from octop.infra.backend import sandbox_cleanup as cleanup

CURRENT = "b" * 64
OLD = "a" * 64
SITE = "moss-server/moss-server/1"


def sandbox(policy="c", *, owner=OLD, init=False):
    child = Mock()
    child.name = f"mosswork_private_{policy * 24}" + ("_init" if init else "")
    child.status = "exited" if init else "running"
    child.labels = {
        cleanup.OWNER: owner,
        cleanup.SITE: SITE,
        "mosswork.agent.id": "same-expert",
        "mosswork.isolation.policy": policy * 64,
    }
    if init:
        child.labels["mosswork.sandbox.init"] = "1"
    child.attrs = {
        "Config": {"Cmd": ["sleep", "infinity"]},
        "HostConfig": {"NetworkMode": "none" if init else "bridge"},
        "Mounts": [{"Type": "volume", "Name": "mosswork_workspace_" + "f" * 24}],
    }
    child.top.return_value = {"Processes": [["100", "sleep"]]}
    child.stop.side_effect = lambda **kw: setattr(child, "status", "exited")
    return child


@pytest.fixture
def docker(monkeypatch):
    client = Mock()
    client.volumes.get.return_value.attrs = {"Labels": {"mosswork.agent.id": "same-expert"}}
    parent = Mock(id=CURRENT, status="running")
    parent.labels = {
        "com.docker.compose.project": "moss-server",
        "com.docker.compose.service": "moss-server",
        "com.docker.compose.container-number": "1",
        "com.docker.compose.oneoff": "False",
    }

    def inspect(identity):
        if identity == CURRENT[:12]:
            return parent
        raise NotFound("removed")

    client.containers.get.side_effect = inspect
    monkeypatch.setattr(cleanup.socket, "gethostname", lambda: CURRENT[:12])
    monkeypatch.setattr(cleanup.DockerClient, "from_env", lambda **kw: client)
    monkeypatch.setattr(cleanup, "_owner", {})
    return client


def test_upgrade_keeps_every_live_container_of_the_same_expert_and_all_volumes(docker):
    old, helper = sandbox(), sandbox(init=True)
    current = [sandbox("d", owner=CURRENT), sandbox("e", owner=CURRENT)]
    docker.containers.list.return_value = [old, helper, *current]
    cleanup.prepare_monolith_sandboxes()
    assert cleanup.owner_labels() == {cleanup.SITE: SITE, cleanup.OWNER: CURRENT}
    old.stop.assert_called_once()
    helper.stop.assert_not_called()
    for child in (old, helper):
        child.remove.assert_called_once_with(v=False, force=False)
    for child in current:
        child.stop.assert_not_called()
        child.remove.assert_not_called()
    docker.volumes.remove.assert_not_called()


@pytest.mark.parametrize(
    "case", ["busy", "worker", "foreign", "legacy", "init", "unknown", "volume", "owner"]
)
def test_skip_unverified_or_active_sandbox(docker, case):
    child = sandbox(init=case == "init")
    if case == "busy":
        child.top.return_value["Processes"].append(["101", "python"])
    elif case == "worker":
        child.labels["org.mosswork.node"] = "worker-a"
    elif case == "foreign":
        child.labels[cleanup.SITE] = "other/moss-server/1"
    elif case == "legacy":
        del child.labels[cleanup.OWNER]
    elif case == "init":
        child.status = "running"
    elif case == "unknown":
        child.top.side_effect = DockerException("unavailable")
    elif case == "volume":
        child.attrs["Mounts"][0]["Name"] = "foreign"
    elif case == "owner":
        docker.volumes.get.return_value.attrs = {"Labels": {"mosswork.agent.id": "another"}}
    docker.containers.list.return_value = [child]
    cleanup.prepare_monolith_sandboxes()
    child.stop.assert_not_called()
    child.remove.assert_not_called()


def test_preserve_live_parent_and_check_stop_proof(docker):
    child = sandbox()
    docker.containers.get.side_effect = None
    docker.containers.get.return_value.status = "running"
    cleanup._reclaim(docker, child, SITE, CURRENT)
    child.stop.assert_not_called()
    docker.containers.get.return_value.status = "exited"
    child.stop.side_effect = None
    cleanup._reclaim(docker, child, SITE, CURRENT)
    child.stop.assert_called_once()
    child.remove.assert_not_called()
