"""Tests for offline CLI DB helpers."""

from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner

from octop.cli.main import cli
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.agents import AgentRepo
from octop.infra.db.repos.threads import ThreadRepo
from octop.infra.utils.paths import PathLayout
from octop.infra.utils.ulid import new_ulid


@pytest.fixture
def fake_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    return tmp_path


def _bootstrap(fake_home: Path) -> None:
    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["init", "--admin-username", "alice", "--admin-password", "TestPass12", "--yes"],
    )
    assert result.exit_code == 0, result.output


def test_operator_registers_private_sudocode_offline(fake_home: Path) -> None:
    import json

    from octop.cli.support.db import open_cli_services

    _bootstrap(fake_home)
    runner = CliRunner()
    profile = fake_home / "profile"
    profile.mkdir()
    args = [
        "agent",
        "add-acp",
        "--engine",
        "sudocode",
        "Local",
        "--user",
        "alice",
        "--profile",
        str(profile),
    ]
    assert runner.invoke(cli, args).exit_code != 0
    (profile / "sudocode.json").write_text("{}", encoding="utf-8")
    result = runner.invoke(cli, args)
    assert result.exit_code == 0, result.output
    aid = json.loads(result.output)["agent_id"]
    assert str(profile) not in result.output
    assert runner.invoke(cli, args).exit_code != 0
    bind = ["agent", "bind-acp-template", aid, "--user", "alice", "--template"]
    assert runner.invoke(cli, [*bind, "missing"]).exit_code != 0
    for _ in range(2):
        result = runner.invoke(cli, [*bind, "sudoapi-ops"])
        assert result.exit_code == 0, result.output
    with open_cli_services() as services:
        assert services.repos.agent_repo.get(aid).template_name == "sudoapi-ops"
        assert services.repos.acp_repo.placements().keys() == {aid}
        assert services.repos.agent_repo.managed_agent_ids() == {aid}


def test_operator_registers_nexus_profile_offline(fake_home: Path) -> None:
    import json

    from octop.cli.support.db import open_cli_services
    from tests.support.nexus_chat import write_nexus_profile

    _bootstrap(fake_home)
    profile = fake_home / "managed"
    write_nexus_profile(profile)
    args = [
        "agent",
        "add-acp",
        "--engine",
        "sudocode",
        "Remote",
        "--user",
        "alice",
        "--profile",
        str(profile),
    ]
    runner = CliRunner()
    assert runner.invoke(cli, args).exit_code != 0
    args.extend(["--transport", "nexus"])
    result = runner.invoke(cli, args)
    assert result.exit_code == 0, result.output
    assert str(profile) not in result.output and "node.invalid" not in result.output
    with open_cli_services() as services:
        assert services.repos.acp_repo.placements().keys() == {
            json.loads(result.output)["agent_id"]
        }
    assert not (profile / "calls").exists()


def test_operator_cohost_requires_sudocode_and_derives_its_project(fake_home: Path) -> None:
    import hashlib
    import json

    from octop.infra.native_host.nexus_chat import NexusProfile
    from tests.support.nexus_chat import write_nexus_profile

    profile = fake_home / "deployment"
    write_nexus_profile(profile)
    file = profile / "nexus.json"
    original = json.loads(file.read_bytes())
    old_digest = hashlib.sha256(
        json.dumps(original, sort_keys=True).encode() + b"\0" + (profile / "ca.pem").read_bytes()
    ).hexdigest()
    for raw in (original, dict(original, runtime="managed_child")):
        file.write_text(json.dumps(raw))
        assert NexusProfile.read(profile).binding(profile) == old_digest
    cohost = dict(original, runtime="cohost")
    file.write_text(json.dumps(cohost))
    with pytest.raises(ValueError):
        NexusProfile.read(profile)
    del cohost["workspace"]
    file.write_text(json.dumps(cohost))
    with pytest.raises(ValueError):
        NexusProfile.read(profile, engine="deepagent")
    deployment = NexusProfile.read(profile)
    assert deployment.binding(profile) != old_digest
    assert deployment.workspace_for("thread-1") == "/agents/remote-engine/workspaces/thread-1"
    for unsafe in ("", "..", "other/thread", "/absolute", "x" * 129):
        with pytest.raises(PermissionError):
            deployment.workspace_for(unsafe)
    for invalid in (
        {"runtime": "auto"},
        {"agent_id": "../elsewhere"},
        {"runtime": "managed_child"},
    ):
        file.write_text(json.dumps(cohost | invalid))
        with pytest.raises(ValueError):
            NexusProfile.read(profile)


def test_list_agents_offline(fake_home: Path) -> None:
    _bootstrap(fake_home)
    paths = PathLayout(fake_home / ".mosswork")
    db = SqlitePool(paths.db)
    AgentRepo(db).create(agent_id="ag1", user_id=1, name="Bot")
    db.close()

    from octop.cli.support.db import list_agents_offline

    rows = list_agents_offline(as_user="alice")
    assert len(rows) == 1
    assert rows[0]["agent_id"] == "ag1"


def test_list_threads_offline(fake_home: Path) -> None:
    _bootstrap(fake_home)
    paths = PathLayout(fake_home / ".mosswork")
    db = SqlitePool(paths.db)
    AgentRepo(db).create(agent_id="ag1", user_id=1, name="Bot")
    tid = new_ulid()
    ThreadRepo(db).insert(
        thread_id=tid,
        agent_id="ag1",
        user_id=1,
        channel_type="dashboard",
        session_key="ag1:dashboard:1:dm",
        title="hello",
    )
    db.close()

    from octop.cli.support.db import list_threads_offline

    rows = list_threads_offline(agent_id="ag1", as_user="alice", limit=10)
    assert len(rows) == 1
    assert rows[0]["thread_id"] == tid
    assert rows[0]["has_messages"] is None


def test_agent_list_offline_flag(fake_home: Path) -> None:
    _bootstrap(fake_home)
    paths = PathLayout(fake_home / ".mosswork")
    db = SqlitePool(paths.db)
    AgentRepo(db).create(agent_id="ag1", user_id=1, name="Bot")
    db.close()

    runner = CliRunner()
    result = runner.invoke(cli, ["agent", "list", "--user", "alice"])
    assert result.exit_code == 0, result.output
    assert "ag1" in result.output


@pytest.fixture
def english_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("octop.cli.support.db.resolve_cli_locale", lambda: "en")
    monkeypatch.setenv("COLUMNS", "200")


@pytest.mark.usefixtures("english_cli")
def test_agent_list_shows_which_agents_run_on_the_global_model(fake_home: Path) -> None:
    _bootstrap(fake_home)
    paths = PathLayout(fake_home / ".mosswork")
    db = SqlitePool(paths.db)
    AgentRepo(db).create(agent_id="ag1", user_id=1, name="Bot")
    AgentRepo(db).create(agent_id="ag2", user_id=1, name="Coder", default_model="acme/big")
    db.close()
    runner = CliRunner()
    assert (
        runner.invoke(cli, ["models", "active", "--provider", "acme", "--model", "small"]).exit_code
        == 0
    )

    result = runner.invoke(cli, ["agent", "list", "--user", "alice"])
    assert result.exit_code == 0, result.output
    rows = {line.split("│")[1].strip(): line for line in result.output.splitlines() if "│" in line}
    assert "(global: acme/small)" in rows["ag1"]
    assert "acme/big" in rows["ag2"]
    assert "global" not in rows["ag2"]


@pytest.mark.usefixtures("english_cli")
def test_agent_list_says_when_no_model_is_set_anywhere(fake_home: Path) -> None:
    _bootstrap(fake_home)
    paths = PathLayout(fake_home / ".mosswork")
    db = SqlitePool(paths.db)
    AgentRepo(db).create(agent_id="ag1", user_id=1, name="Bot")
    db.close()

    result = CliRunner().invoke(cli, ["agent", "list", "--user", "alice"])
    assert result.exit_code == 0, result.output
    assert "(not set)" in result.output


@pytest.mark.usefixtures("english_cli")
def test_models_active_explains_an_unset_default(fake_home: Path) -> None:
    _bootstrap(fake_home)
    runner = CliRunner()

    unset = runner.invoke(cli, ["models", "active"])
    assert unset.exit_code == 0, unset.output
    assert unset.output.strip() != "/"
    assert "No global default model is set" in unset.output
    assert "moss-server models active --provider" in unset.output

    runner.invoke(cli, ["models", "active", "--provider", "acme", "--model", "small"])
    shown = runner.invoke(cli, ["models", "active"])
    assert shown.output.strip() == "acme / small"
