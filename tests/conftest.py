"""Shared pytest fixtures."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]

# Modules whose tests boot MossworkServer, real harness, browser tooling, or bwrap.
# Tagged ``slow`` so ``make test-fast`` can skip them during local iteration.
_SLOW_TEST_MODULES = frozenset(
    {
        "tests/unit/browser/test_browser_setup.py",
        "tests/unit/infra/utils/test_bwrap.py",
        "tests/unit/agents/test_skills_hub_raw.py",
        "tests/unit/agents/test_skillhub_market.py",
        "tests/unit/gateway/test_attachment_hints.py",
        "tests/unit/agents/test_agent_manager.py",
        "tests/unit/agents/test_agent_registry.py",
        "tests/unit/api/test_jwt_auth_middleware.py",
        "tests/unit/api/test_openapi_meta.py",
        "tests/unit/api/test_exception_handlers.py",
    },
)


def _module_path(nodeid: str) -> str:
    return nodeid.split("::", 1)[0]


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        module = _module_path(item.nodeid)
        if module in _SLOW_TEST_MODULES or module.startswith("tests/integration/"):
            item.add_marker(pytest.mark.slow)


@pytest.fixture(scope="session")
def repo_root() -> Path:
    return _REPO_ROOT


@pytest.fixture
def full_skillhub_snapshot() -> None:
    """Opt in to the complete optional market catalog for catalog acceptance."""


@pytest.fixture(scope="session")
def _empty_skillhub_snapshot(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("empty-skillhub-snapshot")


@pytest.fixture(autouse=True)
def _isolate_optional_market_catalog(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    _empty_skillhub_snapshot: Path,
) -> None:
    """Keep unrelated server tests independent of the optional bundled dataset.

    Full catalog parsing and server seeding opt in via full_skillhub_snapshot.
    The normal production seeder still runs, using its supported absent-snapshot
    path. Each server retains its own database and object directory.
    """
    if "full_skillhub_snapshot" in request.fixturenames:
        return
    from octop.infra.market import packaged_skills, skillhub_defaults

    monkeypatch.setattr(packaged_skills, "PACKAGES", _empty_skillhub_snapshot)

    monkeypatch.setattr(skillhub_defaults, "SNAPSHOT_ROOT", _empty_skillhub_snapshot)


# Creating an agent now starts a multi-hour asyncio.sleep (proactive care
# defaults to on). pytest-asyncio waits for leftover tasks before fixture
# teardown, so any test that boots MossworkServer without going through
# ``mosswork_client`` would hang the suite. Scheduler unit tests opt out.
_PROACTIVE_SCHEDULER_TESTS = "tests/unit/proactive/test_scheduler.py"


@pytest.fixture(autouse=True)
def _suspend_proactive_care_loops(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if _module_path(request.node.nodeid) == _PROACTIVE_SCHEDULER_TESTS:
        return
    from octop.infra.proactive.scheduler import ProactiveCareScheduler

    monkeypatch.setattr(ProactiveCareScheduler, "ensure_scheduled", lambda self, _id: None)

    async def _start_all(self: Any) -> None:
        return None

    monkeypatch.setattr(ProactiveCareScheduler, "start_all", _start_all)
    monkeypatch.setattr(ProactiveCareScheduler, "_schedule", lambda self, _id: None)


@pytest.fixture(autouse=True)
def _isolated_user_home(
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> Path:
    """Per-test HOME outside the test's ``tmp_path``.

    Keeping HOME off ``tmp_path`` avoids polluting directory listings and
    colliding with tests that create ``tmp_path / \"home\"`` themselves.
    Required for xdist so workers never share ``~/.mosswork`` / CLI state.
    """
    home = tmp_path_factory.mktemp("user-home")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    for key in (
        "MOSSWORK_CAPTCHA_PROVIDER",
        "MOSSWORK_CAPTCHA_SITE_KEY",
        "MOSSWORK_CAPTCHA_SECRET",
        "MOSSWORK_CAPTCHA_V3_MIN_SCORE",
    ):
        monkeypatch.delenv(key, raising=False)
    return home


@pytest.fixture
def tmp_mosswork_home(_isolated_user_home: Path) -> Iterator[Path]:
    """Redirect ``~/.mosswork`` under the autouse isolated HOME."""
    mosswork = _isolated_user_home / ".mosswork"
    mosswork.mkdir(exist_ok=True)
    yield mosswork
