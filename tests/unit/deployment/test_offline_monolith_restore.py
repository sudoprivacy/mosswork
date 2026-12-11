"""Restored volume inventories must agree with the retained database instance IDs."""

import importlib.util
import json
from pathlib import Path

import pytest

from octop.infra.backend.isolation import workspace_volume_name

HELPER = Path(__file__).resolve().parents[3] / "docker/enterprise/offline/restore_monolith.py"
spec = importlib.util.spec_from_file_location("offline_restore", HELPER)
assert spec and spec.loader
restore = importlib.util.module_from_spec(spec)
spec.loader.exec_module(restore)


def test_match_restored_workspace_by_instance_and_owner(tmp_path: Path) -> None:
    agents = [(17, "first", 2), (19, "unused", 2)]
    name = workspace_volume_name(tmp_path / "agents" / "first", "17:2")
    item = {"Name": name, "Labels": {"mosswork.agent.id": "first"}, "Driver": "local"}
    inode = tmp_path / "inventory.json"
    inode.write_text(json.dumps([item, {"Name": "unrelated"}]))
    assert restore.volumes(inode, agents, tmp_path) == {"first": name}
    for changed in (
        [item, item],
        [dict(item, Name=workspace_volume_name(tmp_path / "agents" / "first", "11:2"))],
        [dict(item, Labels={})],
        [dict(item, Options={"device": "foreign"})],
    ):
        inode.write_text(json.dumps(changed))
        with pytest.raises(ValueError, match="workspace volume"):
            restore.volumes(inode, agents, tmp_path)
