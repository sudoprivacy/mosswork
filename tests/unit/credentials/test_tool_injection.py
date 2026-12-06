"""tests/unit/credentials/test_tool_injection.py — manager wiring (plan §12.1).

The integration suite runs FakeHarnessAgent stand-ins, so the real
``_build_harness_config`` assembly is verified here: an AgentManager with a
credential broker attached must expose ``credential_http`` in its tools.
"""

from __future__ import annotations

from pathlib import Path

from octop.infra.agents.manager import AgentManager
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.agents import AgentRepo
from octop.infra.db.repos.users import UserRepo
from octop.infra.db.services import RepoBundle
from octop.infra.utils.paths import PathLayout
from octop.infra.utils.ulid import new_ulid


class _StubBroker:
    """Anything the tools builder needs to reference is accepted."""


def test_build_harness_config_injects_credential_http(tmp_path: Path) -> None:
    db = SqlitePool(tmp_path / "inj.db")
    run_migrations(db)
    repos = RepoBundle.from_pool(db)
    uid = UserRepo(db).create(username="alice", password_hash="h", role="user")
    aid = new_ulid()
    AgentRepo(db).create(agent_id=aid, user_id=uid, name="bot")

    manager = AgentManager(repos=repos, paths=PathLayout(tmp_path))
    manager.set_credential_broker(_StubBroker())

    row = repos.agent_repo.get(aid)
    assert row is not None
    cfg = manager._build_harness_config(row)
    names = {str(getattr(t, "name", "")) for t in (cfg.tools or [])}
    assert "credential_http" in names, sorted(names)


def test_without_broker_no_credential_http_tool(tmp_path: Path) -> None:
    db = SqlitePool(tmp_path / "inj2.db")
    run_migrations(db)
    repos = RepoBundle.from_pool(db)
    uid = UserRepo(db).create(username="bob", password_hash="h", role="user")
    aid = new_ulid()
    AgentRepo(db).create(agent_id=aid, user_id=uid, name="bot2")

    manager = AgentManager(repos=repos, paths=PathLayout(tmp_path))
    row = repos.agent_repo.get(aid)
    assert row is not None
    cfg = manager._build_harness_config(row)
    names = {str(getattr(t, "name", "")) for t in (cfg.tools or [])}
    assert "credential_http" not in names
