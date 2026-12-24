import io
import os
import time
import zipfile
from types import SimpleNamespace

import pytest

from octop.infra.agents.plugins.manager import PluginManager
from octop.infra.agents.plugins.site import TARGET, edit, synchronize
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.settings import SettingsRepo


def _local_plugin(manager: PluginManager, plugin_id: str, version: str) -> None:
    directory = manager.plugins_dir / plugin_id
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "plugin.yaml").write_text(
        f"id: {plugin_id}\nname: {plugin_id}\nversion: '{version}'\nentry: main.py\nkind: tool\n"
    )
    (directory / "main.py").write_text(f"VERSION = {version!r}\ndef setup(ctx):\n    pass\n")


def _execution_repo(*states: tuple[str, str, str]) -> SimpleNamespace:
    return SimpleNamespace(
        nodes=lambda: [
            {
                "node_id": node,
                "role": "worker",
                "state": state,
                "incarnation": incarnation,
                "lease_until": time.time() + 600,
            }
            for node, state, incarnation in states
        ]
    )


@pytest.mark.skipif(os.name != "posix", reason="Worker deployment targets Linux")
def test_site_plugins(tmp_path):
    pool = SqlitePool(tmp_path / "db")
    run_migrations(pool)
    repo = SettingsRepo(pool)
    services = SimpleNamespace(
        settings_repo=repo,
        execution_repo=SimpleNamespace(nodes=lambda: [], topology=lambda: ["a", "b"]),
    )
    a, b = [
        PluginManager(plugins_dir=h / "plugins", config_path=h / "config.json")
        for h in [tmp_path / "a", tmp_path / "b"]
    ]
    initial = synchronize(repo, a, tmp_path / "a", None)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr(
            "plugin.yaml",
            "id: example\nname: example\nversion: '1.0'\nentry: main.py\nkind: tool\n",
        )
        archive.writestr("main.py", "def setup(ctx):\n    pass\n")
    edit(services, "upload", data=buf.getvalue())
    assert not repo.publish_plugin_set(initial, "stale", "bad")
    assert edit(services, "list")[0]["sync_status"] == "pending"
    synchronize(repo, a, tmp_path / "a", repo.get(TARGET))
    assert a.list_installed()[0]["loaded"]
    edit(services, "disable", "example")
    synchronize(repo, b, tmp_path / "b", repo.get(TARGET))
    assert not b.list_installed()[0]["enabled"]
    edit(services, "remove", "example")
    for manager, node in [(a, "a"), (b, "b")]:
        synchronize(repo, manager, tmp_path / node, repo.get(TARGET))
        assert manager.list_installed() == []
    assert edit(services, "list") == []


@pytest.mark.skipif(os.name != "posix", reason="Worker deployment targets Linux")
def test_initial_site_plugins_merge_online_workers_and_versions(tmp_path):
    pool = SqlitePool(tmp_path / "db")
    run_migrations(pool)
    repo = SettingsRepo(pool)
    execution = _execution_repo(("a", "ready", "a1"), ("b", "ready", "b1"))
    a = PluginManager(
        plugins_dir=tmp_path / "a" / "plugins", config_path=tmp_path / "a/config.json"
    )
    b = PluginManager(
        plugins_dir=tmp_path / "b" / "plugins", config_path=tmp_path / "b/config.json"
    )
    _local_plugin(a, "alpha", "1.0")
    _local_plugin(a, "shared", "1.0")
    _local_plugin(b, "beta", "1.0")
    _local_plugin(b, "shared", "2.0")

    assert (
        synchronize(
            repo, a, tmp_path / "a", None, node="a", incarnation="a1", execution_repo=execution
        )
        is None
    )
    revision = synchronize(
        repo, b, tmp_path / "b", None, node="b", incarnation="b1", execution_repo=execution
    )
    assert revision
    synchronize(
        repo, a, tmp_path / "a", revision, node="a", incarnation="a1", execution_repo=execution
    )

    installed_a = {item["id"]: item for item in a.list_installed()}
    installed_b = {item["id"]: item for item in b.list_installed()}
    assert set(installed_a) == {"alpha", "beta", "shared"}
    assert set(installed_b) == set(installed_a)
    assert installed_a["shared"]["version"] == "2.0"


@pytest.mark.skipif(os.name != "posix", reason="Worker deployment targets Linux")
def test_registered_offline_worker_does_not_block_initial_merge(tmp_path):
    pool = SqlitePool(tmp_path / "db")
    run_migrations(pool)
    repo = SettingsRepo(pool)
    execution = _execution_repo(("a", "ready", "a1"), ("b", "registered", ""))
    manager = PluginManager(
        plugins_dir=tmp_path / "a" / "plugins", config_path=tmp_path / "a/config.json"
    )
    _local_plugin(manager, "alpha", "1.0")

    revision = synchronize(
        repo, manager, tmp_path / "a", None, node="a", incarnation="a1", execution_repo=execution
    )
    assert revision
