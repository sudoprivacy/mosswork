"""Exercise the DBA handoff with synthetic credentials and a private Unix socket."""

import importlib
import json
import os
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

import pytest

HELPER = Path(__file__).resolve().parents[3] / "docker/enterprise/offline/external_pg.py"
pytestmark = pytest.mark.skipif(os.name != "posix", reason="The offline signer targets Linux")


@pytest.fixture
def handoff(tmp_path):
    values = {name: secrets.token_hex(32) for name in ("db", "im_db", "key")}
    authority = tmp_path / "authority.json"
    authority.write_text(json.dumps(values))
    output = tmp_path / "bootstrap.sql"
    args = [sys.executable, HELPER, authority, output]
    result = subprocess.run(args, capture_output=True, check=True)
    assert result.stdout == result.stderr == b""
    assert stat.S_IMODE(output.stat().st_mode) == 0o600
    return values, output, args


def test_private_handoff(handoff):
    values, output, args = handoff
    sql = output.read_text()
    assert sql.count("SCRAM-SHA-256$") == 2
    assert all(value not in sql for value in values.values())
    assert subprocess.run(args, capture_output=True).returncode != 0
    assert output.read_text() == sql
    output.unlink()
    Path(args[2]).write_text(json.dumps({**values, "db": "not-an-issued-password"}))
    failure = subprocess.run(args, capture_output=True)
    assert failure.returncode and b"not-an-issued-password" not in failure.stderr
    assert not output.exists()


def test_signed_credentials_match_external_role_compose(tmp_path, monkeypatch):
    offline = HELPER.parent
    monkeypatch.syspath_prepend(str(offline))
    provisioning = importlib.import_module("provisioning")
    renderer = importlib.import_module("render")
    site = tmp_path / "site"
    site.mkdir()
    monkeypatch.setattr(provisioning, "STATE", site)
    monkeypatch.setattr(renderer, "STATE", site)
    monkeypatch.setattr(os, "fchown", lambda *args: None)
    monkeypatch.setattr(os, "chown", lambda *args: None)
    sample = (offline / "config/site.env.example").read_text()
    env = site / ".env"
    env.write_text(sample.replace("https://", "http://"))
    settings = provisioning.config(env)
    provisioning.issue(settings, "issue", "")
    issued = json.loads((site / "authority.json").read_bytes())
    root = tmp_path / "data"
    root.mkdir()
    roles = ["communication", "control", "web", "edge"]
    images = {kind: {"ref": "fixture:" + kind} for kind in ("app", "im", "edge")}
    services = renderer.render(settings, roles, root, tmp_path, images, "123")["services"]
    assert set(services) == {*roles, "im-migrate", "initialize", "pg-preflight"}
    for role in ("web", "control", "initialize", "communication", "im-migrate"):
        im = role in ("communication", "im-migrate")
        key = "MOSSWORK_IM_DATABASE_URL" if im else "MOSSWORK_DATABASE_URL"
        url = urlsplit(services[role]["environment"][key])
        assert f"{url.hostname}:{url.port}" == settings["PG_ENDPOINT"]
        assert (url.username, url.path) == (
            ("im_app", "/mosswork_im") if im else ("mosswork_app", "/mosswork")
        )
        assert url.password == issued["im_db" if im else "db"]
    subprocess.run(
        [sys.executable, HELPER, site / "authority.json", tmp_path / "dba.sql"], check=True
    )


def test_dba_bootstrap(tmp_path, handoff):
    if os.getuid() == 0 or not all(shutil.which(cmd) for cmd in ("psql", "initdb", "pg_ctl")):
        pytest.skip("Requires a non-root user and PostgreSQL server binaries on PATH")
    values, sql, _ = handoff
    env = {k: v for k, v in os.environ.items() if not k.startswith("PG")}
    dba_password = secrets.token_hex(24)
    pwfile = tmp_path / "init-password"
    pwfile.write_text(dba_password)
    pwfile.chmod(0o600)
    data = tmp_path / "pgdata"
    subprocess.run(
        [
            "initdb",
            "-D",
            data,
            "-U",
            "dba",
            "--pwfile",
            pwfile,
            "-A",
            "scram-sha-256",
            "--no-locale",
        ],
        env=env,
        capture_output=True,
        check=True,
    )
    # Keep the socket path short even with a deeply nested pytest base directory.
    with tempfile.TemporaryDirectory(prefix="mwpg-") as sock:
        options = f"-c listen_addresses='' -k '{sock}' -p 5432"
        server = ["pg_ctl", "-D", data, "-w"]
        subprocess.run(
            [*server, "-l", tmp_path / "pg.log", "-o", options, "start"], env=env, check=True
        )
        try:

            def psql(*args, user="dba", db="postgres", password=dba_password, ok=True):
                return subprocess.run(
                    [
                        "psql",
                        "-X",
                        "-w",
                        "-qAt",
                        "-v",
                        "ON_ERROR_STOP=1",
                        "-h",
                        sock,
                        "-p",
                        "5432",
                        "-U",
                        user,
                        "-d",
                        db,
                        *args,
                    ],
                    env={**env, "PGPASSWORD": password},
                    capture_output=True,
                    text=True,
                    check=ok,
                )

            shared_acl = (
                "SELECT coalesce(datacl::text, 'default') FROM pg_database WHERE datname='postgres'"
            )
            before = psql("-c", shared_acl).stdout
            # Both kinds of pre-existing names must be rejected before acquiring anything.
            psql("-c", "CREATE DATABASE mosswork_im")
            assert psql("-f", sql, ok=False).returncode != 0
            assert (
                psql("-c", "SELECT rolname FROM pg_roles WHERE rolname='mosswork_app'").stdout == ""
            )
            psql("-c", "ALTER DATABASE mosswork_im RENAME TO existing_database")
            psql("-c", "CREATE ROLE im_app")
            assert psql("-f", sql, ok=False).returncode != 0
            assert (
                psql("-c", "SELECT datname FROM pg_database WHERE datname='mosswork'").stdout == ""
            )
            psql("-c", "ALTER ROLE im_app RENAME TO existing_role")
            applied = psql("-f", sql)
            assert "SCRAM-SHA-256" not in applied.stdout + applied.stderr
            assert psql("-c", shared_acl).stdout == before
            assert psql("-f", sql, ok=False).returncode != 0
            for role, db, key, other in (
                ("mosswork_app", "mosswork", "db", "mosswork_im"),
                ("im_app", "mosswork_im", "im_db", "mosswork"),
            ):
                login = {"user": role, "password": values[key]}
                psql("-c", "CREATE TABLE public.fixture (id integer)", db=db, **login)
                assert psql("-c", "SELECT 1", db=other, ok=False, **login).returncode != 0
                assert (
                    psql("-c", "SELECT 1", db=db, user=role, password="wrong", ok=False).returncode
                    != 0
                )
                limits = psql(
                    "-c",
                    "SELECT rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls FROM pg_roles WHERE rolname=current_user",
                    db=db,
                    **login,
                )
                assert limits.stdout.strip() == "f"
        finally:
            subprocess.run([*server, "-m", "immediate", "stop"], env=env, check=True)
