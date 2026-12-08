"""tests/unit/credentials/test_crypto.py"""

from __future__ import annotations

from pathlib import Path

import pytest
from cryptography.fernet import InvalidToken

from octop.infra.connectors.crypto import decrypt_credentials, encrypt_credentials
from octop.infra.credentials.crypto import decrypt_payload, encrypt_payload
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.secrets import SecretRepo

CONNECTOR_KEY = "connector_fernet"
CREDENTIAL_KEY = "credential_fernet"


@pytest.fixture
def repo(tmp_path: Path) -> SecretRepo:
    pool = SqlitePool(tmp_path / "s.db")
    run_migrations(pool)
    return SecretRepo(pool)


def test_keys_are_isolated(repo: SecretRepo):
    blob = encrypt_payload(repo, CREDENTIAL_KEY, {"password": "s3cret"})
    with pytest.raises(InvalidToken):
        decrypt_payload(repo, CONNECTOR_KEY, blob)


def test_roundtrip(repo: SecretRepo):
    blob = encrypt_payload(repo, CREDENTIAL_KEY, {"api_key": "k", "n": 1})
    assert decrypt_payload(repo, CREDENTIAL_KEY, blob) == {"api_key": "k", "n": 1}


def test_non_dict_payload_decodes_to_empty(repo: SecretRepo):
    from cryptography.fernet import Fernet

    raw = repo.get_or_create(CREDENTIAL_KEY, Fernet.generate_key)
    blob = Fernet(raw).encrypt(b'["not", "a", "dict"]')
    assert decrypt_payload(repo, CREDENTIAL_KEY, blob) == {}


def test_connector_compat_layer_uses_connector_key(repo: SecretRepo):
    blob = encrypt_credentials(repo, {"token": "t"})
    assert decrypt_credentials(repo, blob) == {"token": "t"}
    # The compat layer must not decrypt under the credential key.
    with pytest.raises(InvalidToken):
        decrypt_payload(repo, CREDENTIAL_KEY, blob)


def test_ciphertexts_differ_between_keys(repo: SecretRepo):
    payload = {"x": "y"}
    a = encrypt_payload(repo, CONNECTOR_KEY, payload)
    b = encrypt_payload(repo, CREDENTIAL_KEY, payload)
    assert a != b
