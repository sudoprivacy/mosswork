"""Multi-host barriers across distinct PostgreSQL business and IM databases."""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo


@pytest.fixture
def sync(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[3] / "docker/enterprise/offline")
    )
    import upgrade_sync

    monkeypatch.setattr(upgrade_sync, "POLL", 0.02)
    for key in (
        "MOSSWORK_DATABASE_URL",
        "MOSSWORK_IM_DATABASE_URL",
        "MOSSWORK_OFFLINE_PG_FINGERPRINT",
    ):
        monkeypatch.delenv(key, raising=False)
        monkeypatch.delenv(key + "_FILE", raising=False)
    return upgrade_sync


@pytest.fixture
def pair(sync: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[tuple[str, str]]:
    admin_url = os.getenv("MOSSWORK_IM_TEST_DATABASE_URL")
    if not admin_url:
        pytest.skip("dedicated temporary PostgreSQL admin URL required")
    names = []
    urls = []
    try:
        for purpose in ("business", "im"):
            name = f"moss_upgrade_{purpose}_{uuid.uuid4().hex[:12]}"
            with psycopg.connect(admin_url, autocommit=True) as admin:
                admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
            names.append(name)
            params = conninfo_to_dict(admin_url)
            params["dbname"] = name
            urls.append(make_conninfo(**params))
        with psycopg.connect(urls[0]) as business:
            business.execute("CREATE TABLE offline_site (identity TEXT)")
            business.execute("INSERT INTO offline_site VALUES ('office')")
            business.execute("CREATE TABLE settings (key TEXT,value TEXT)")
            business.execute("""INSERT INTO settings VALUES
                ('execution.workers','{"worker-a":"http://a","worker-b":"http://b"}')""")
        with psycopg.connect(urls[1]) as im:
            im.execute("CREATE TABLE schema_migrations(version bigint)")
            im.execute("INSERT INTO schema_migrations VALUES (16)")
        monkeypatch.setenv("MOSSWORK_DATABASE_URL", urls[0])
        path = tmp_path / "im.txt"
        path.write_text(urls[1])
        monkeypatch.setenv("MOSSWORK_IM_DATABASE_URL_FILE", str(path))
        yield urls[0], urls[1]
    finally:
        with psycopg.connect(admin_url, autocommit=True) as admin:
            for name in names:
                admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


def args(stage: str, roles: str, **settings: str) -> list[str]:
    options = {
        "site": "office",
        "batch": "night-1",
        "bundle": "a" * 64,
        "source": "v0.0.19",
        "roles": roles,
        "workers": "worker-a,worker-b",
        "pg-mode": "issued",
        "timeout": "0",
        **settings,
    }
    return [stage, *(part for key, value in options.items() for part in ["--" + key, value])]


def test_edge_and_invalid_roles(sync: Any) -> None:
    assert sync.main(args("joined", "edge")) == 0
    with pytest.raises(ValueError, match="unexpected role"):
        sync.main(args("joined", "pg", **{"pg-mode": "customer"}))


def test_simultaneous_hosts_and_resume(sync: Any, pair: tuple[str, str]) -> None:
    hosts = ["pg,communication,web,edge", "worker-a,worker-b", "control"]
    assert sync.main(args("joined", "worker-a")) == 75
    assert sync.main(args("joined", "control")) == 75
    assert sync.main(args("joined", hosts[0])) == 75
    assert sync.main(args("joined", "worker-a")) == 75
    assert sync.main(args("joined", "control")) == 75
    with ThreadPoolExecutor(max_workers=3) as pool:
        for stage in sync.STAGES:
            futures = [pool.submit(sync.main, args(stage, host, timeout="10")) for host in hosts]
            assert [future.result() for future in futures] == [0, 0, 0]
            assert sync.main(args(stage, "control")) == 0
            if stage == "healthy":
                with pytest.raises(ValueError, match="another upgrade"):
                    sync.main(args("joined", "control", batch="night-2"))
    assert sync.main(args("joined", "control", batch="night-2", source="v0.0.20")) == 75
    with pytest.raises(ValueError, match="another upgrade"):
        sync.main(args("published", "worker-a"))


def test_issued_requires_proof_to_omit_pg(
    sync: Any, pair: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    roles = "web,communication,worker-a,worker-b"
    assert sync.main(args("joined", "control")) == 75
    assert sync.main(args("joined", roles)) == 75
    assert sync.main(args("joined", "control")) == 75
    monkeypatch.setattr(sync, "legacy_external_pg", lambda app, im: True)
    assert sync.main(args("joined", "control")) == 0
    assert sync.main(args("joined", roles)) == 0
    with psycopg.connect(pair[0]) as conn:
        assert conn.execute("SELECT spec->>'mode' FROM moss_offline_upgrade_sync").fetchone() == (
            "issued",
        )
    assert sync.main(args("drained", "pg")) == 75
    with pytest.raises(ValueError, match="unexpected managed pg"):
        sync.main(args("drained", "control"))


def test_mixed_batch_and_permissions(
    sync: Any, pair: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(ValueError, match="wrong business"):
        sync.main(args("joined", "control", site="other"))
    with pytest.raises(ValueError, match="topology"):
        sync.main(args("joined", "control", workers="worker-a"))
    assert sync.main(args("joined", "control")) == 75
    with pytest.raises(ValueError, match="previous upgrade"):
        sync.main(args("drained", "worker-a"))
    with pytest.raises(ValueError, match="mismatch"):
        sync.main(args("joined", "worker-a", source="v0.0.18"))
    with pytest.raises(ValueError, match="mismatch"):
        sync.main(args("joined", "communication", bundle="b" * 64))
    with pytest.raises(ValueError, match="another upgrade"):
        sync.main(args("joined", "communication", batch="other"))
    with monkeypatch.context() as im:
        im.delenv("MOSSWORK_DATABASE_URL")
        assert sync.main(args("joined", "communication")) == 75
    with monkeypatch.context() as business:
        business.delenv("MOSSWORK_IM_DATABASE_URL_FILE")
        assert sync.main(args("joined", "pg,web,worker-a,worker-b")) == 75
    assert sync.main(args("joined", "control")) == 0


def test_customer_pg_and_reconnect(
    sync: Any, pair: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    real = psycopg.connect
    attempts = 0

    def connect(*pos: Any, **kwargs: Any) -> Any:
        nonlocal attempts
        attempts += 1
        if attempts == 2:
            raise psycopg.OperationalError("disconnect")
        return real(*pos, **kwargs)

    monkeypatch.setattr(psycopg, "connect", connect)
    roles = "control,communication,web,worker-a,worker-b"
    assert sync.main(args("joined", roles, timeout="5", **{"pg-mode": "customer"})) == 0
    assert attempts == 4
