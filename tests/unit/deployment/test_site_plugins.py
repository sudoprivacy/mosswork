import io
import os
import zipfile
from types import SimpleNamespace

import pytest

from octop.infra.agents.plugins.manager import PluginManager
from octop.infra.agents.plugins.site import TARGET, edit, synchronize
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.settings import SettingsRepo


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
