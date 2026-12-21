"""An offline Worker activates only complete, independently verified plugin sets."""

import json
import os

import pytest

from octop.infra.agents.plugins.delivery import apply_set, pack_set


@pytest.mark.skipif(os.name != "posix", reason="Worker deployment targets Linux")
def test_node_sets_are_verified_loaded_and_retryable(tmp_path):
    source = tmp_path / "src"
    plugin = source / "plugins" / "example"
    plugin.mkdir(parents=True)
    (plugin / "plugin.yaml").write_text(
        "id: example\nname: example\nversion: '1.0'\nentry: main.py\nkind: tool\n"
    )
    (plugin / "main.py").write_text("def setup(ctx):\n    pass\n")
    baseline = tmp_path / "baseline"
    digest = pack_set(source, baseline, set())
    homes = [tmp_path / "worker-a", tmp_path / "worker-b"]
    for home in homes:
        home.mkdir()
        apply_set(baseline, home, digest)
    updated = tmp_path / "updated"
    (plugin / "main.py").write_text("raise RuntimeError('not loadable')\n")
    broken = pack_set(source, updated, set())
    with pytest.raises(RuntimeError, match="not loadable"):
        apply_set(updated, homes[1], broken)
    for home in homes:
        assert (home / "plugin-releases" / "current").resolve().name == digest
    (updated / "plugins" / "example" / "main.py").write_text("# incomplete transfer")
    with pytest.raises(ValueError, match="differ"):
        apply_set(updated, homes[1], broken)
    apply_set(baseline, homes[0], digest)
    disabled = tmp_path / "disabled"
    (plugin / "main.py").write_text("def setup(ctx):\n    pass\n")
    disabled_digest = pack_set(source, disabled, {"example"})
    apply_set(disabled, homes[0], disabled_digest)
    assert json.loads((homes[0] / "plugin-releases/current/policy.json").read_text())["plugins"][
        "example"
    ] == {"enabled": False}
    assert (homes[1] / "plugin-releases/current").resolve().name == digest


def test_catalog_uses_current_reports_from_available_nodes(monkeypatch):
    from octop.infra.agents.plugins import delivery

    plugin = {"id": "example", "sha256": "approved", "enabled": True, "loaded": True}
    offline = {"online": False, "reported": True, "plugins": []}
    ready = {"online": True, "reported": True, "plugins": [plugin]}
    nodes = [offline, ready]
    monkeypatch.setattr(delivery, "deployment_status", lambda _: {"nodes": nodes})
    assert delivery.shared_plugins(None) == [plugin]
    nodes.append({**ready, "plugins": [{**plugin, "sha256": "older"}]})
    assert delivery.shared_plugins(None) == []
    nodes[-1] = {**ready, "reported": False}
    assert delivery.shared_plugins(None) == []


def test_report_differences_exclude_unverified_workers():
    from octop.infra.agents.plugins.delivery import compare_reports

    plugin = {"id": "test", "version": "1", "sha256": "a", "enabled": True, "loaded": True}
    ready = {"online": True, "reported": True, "plugins": [plugin]}
    second = {**ready, "plugins": [{**plugin, "sha256": "b", "enabled": False}]}
    assert compare_reports([ready, ready]) == {}
    assert compare_reports([ready, second]) == {"test": ["sha256", "enabled"]}
    assert compare_reports([ready, {**ready, "plugins": []}]) == {"test": ["missing"]}
    assert (
        compare_reports([ready, {**second, "online": False}, {**second, "reported": False}]) == {}
    )
