"""Exact username/display_name lookup backing the console review filters."""

from __future__ import annotations

from pathlib import Path

import pytest

from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.users import UserRepo


@pytest.fixture
def users(tmp_path: Path) -> UserRepo:
    db = SqlitePool(tmp_path / "test.db")
    run_migrations(db)
    return UserRepo(db)


def test_search_by_exact_name_matches_username_or_display_name(users: UserRepo) -> None:
    users.create(username="alice", password_hash="h", role="user")
    bob = users.create(
        username="bob", password_hash="h", role="user", display_name="测试员工"
    )

    by_username = users.search_by_exact_name("alice")
    by_display = users.search_by_exact_name("测试员工")

    assert [row.id for row in by_username] == [by_username[0].id]
    assert [row.id for row in by_display] == [bob]


def test_search_by_exact_name_rejects_partial_and_disabled(users: UserRepo) -> None:
    users.create(username="test", password_hash="h", role="user", display_name="员工甲")
    disabled = users.create(username="gone", password_hash="h", role="user", display_name="员工乙")
    users.set_disabled(disabled, True)

    assert users.search_by_exact_name("tes") == []
    assert users.search_by_exact_name("员工") == []
    assert users.search_by_exact_name("员工乙") == []
    assert [row.username for row in users.search_by_exact_name("员工甲")] == ["test"]
