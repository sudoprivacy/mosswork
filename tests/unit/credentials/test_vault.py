"""tests/unit/credentials/test_vault.py"""

from __future__ import annotations

from pathlib import Path

import pytest

from octop.infra.credentials.crypto import encrypt_payload
from octop.infra.credentials.vault import (
    CREDENTIAL_FERNET_KEY,
    LocalEncryptedAdapter,
    make_vault_ref,
)
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos._base import insert_returning_id, now_ts
from octop.infra.db.repos.secrets import SecretRepo
from octop.infra.errors import ErrorCode, MossworkError


@pytest.fixture
def db(tmp_path: Path) -> SqlitePool:
    pool = SqlitePool(tmp_path / "v.db")
    run_migrations(pool)
    return pool


@pytest.fixture
def vault(db: SqlitePool) -> LocalEncryptedAdapter:
    return LocalEncryptedAdapter(db, SecretRepo(db))


def _make_credential(db: SqlitePool) -> int:
    with db.transaction() as conn:
        return insert_returning_id(
            conn,
            "INSERT INTO credentials"
            " (credential_id, template_id, owner_user_id, display_name, scope_type,"
            "  status, current_version, created_at, updated_at)"
            " VALUES ('cred_x', 'tpl', 1, 'n', 'user', 'active', 1, ?, ?)",
            (now_ts(), now_ts()),
        )


def test_put_and_resolve_roundtrip(vault: LocalEncryptedAdapter, db: SqlitePool):
    cid = _make_credential(db)
    ref = vault.put_version(cid, 1, {"password": "s3cret", "username": "u"})
    assert ref.startswith("local:")
    assert vault.resolve_for_broker(ref, cid) == {"password": "s3cret", "username": "u"}


def test_resolve_rejects_credential_mismatch(vault: LocalEncryptedAdapter, db: SqlitePool):
    cid = _make_credential(db)
    ref = vault.put_version(cid, 1, {"password": "x"})
    with pytest.raises(MossworkError) as ei:
        vault.resolve_for_broker(ref, cid + 999)
    assert ei.value.code == ErrorCode.CREDENTIAL_VAULT_UNAVAILABLE


def test_corrupt_blob_fails_closed_without_leaking(vault: LocalEncryptedAdapter, db: SqlitePool):
    cid = _make_credential(db)
    ref = vault.put_version(cid, 1, {"password": "hunter2"})
    version_id = ref[len("local:") :]
    with db.transaction() as conn:
        conn.execute(
            "UPDATE credential_versions SET secret_blob = ? WHERE credential_version_id = ?",
            (b"garbage-not-a-fernet-token", version_id),
        )
    with pytest.raises(MossworkError) as ei:
        vault.resolve_for_broker(ref, cid)
    assert ei.value.code == ErrorCode.CREDENTIAL_VAULT_UNAVAILABLE
    # The exception text must not carry blob bytes.
    assert b"garbage" not in str(ei.value).encode()


def test_blob_encrypted_under_credential_key(vault: LocalEncryptedAdapter, db: SqlitePool):
    secrets = SecretRepo(db)
    cid = _make_credential(db)
    vault.put_version(cid, 1, {"password": "plain-value"})
    with db.connect() as conn:
        row = conn.execute(
            "SELECT secret_blob FROM credential_versions WHERE credential_id = ?", (cid,)
        ).fetchone()
    blob = bytes(row["secret_blob"])
    assert b"plain-value" not in blob
    # A blob encrypted under the wrong key must fail closed on resolve.
    wrong = encrypt_payload(secrets, "connector_fernet", {"password": "plain-value"})
    with db.transaction() as conn:
        conn.execute(
            "UPDATE credential_versions SET secret_blob = ? WHERE credential_id = ?",
            (wrong, cid),
        )
    with pytest.raises(MossworkError):
        vault.resolve_for_broker(make_vault_ref(_current_version_id(db, cid)), cid)


def _current_version_id(db: SqlitePool, cid: int) -> str:
    with db.connect() as conn:
        row = conn.execute(
            "SELECT credential_version_id FROM credential_versions"
            " WHERE credential_id = ? ORDER BY version DESC LIMIT 1",
            (cid,),
        ).fetchone()
    return str(row["credential_version_id"])


def test_retire_and_health(vault: LocalEncryptedAdapter, db: SqlitePool):
    cid = _make_credential(db)
    ref = vault.put_version(cid, 1, {"password": "x"})
    vault.retire_version(ref)
    with db.connect() as conn:
        row = conn.execute(
            "SELECT retired_at FROM credential_versions WHERE credential_id = ?", (cid,)
        ).fetchone()
    assert row["retired_at"] is not None
    assert vault.health() == "ready"


def test_key_name_is_credential_fernet():
    assert CREDENTIAL_FERNET_KEY == "credential_fernet"
