"""Fernet encryption for connector credentials.

Compatibility shim over the shared payload helper (``infra/credentials/crypto``);
the key name stays ``connector_fernet`` so existing blobs decrypt unchanged.
"""

from __future__ import annotations

from typing import Any

from octop.infra.credentials.crypto import decrypt_payload, encrypt_payload
from octop.infra.db.repos.secrets import SecretRepo

_FERNET_KEY = "connector_fernet"


def encrypt_credentials(repo: SecretRepo, payload: dict[str, Any]) -> bytes:
    return encrypt_payload(repo, _FERNET_KEY, payload)


def decrypt_credentials(repo: SecretRepo, blob: bytes) -> dict[str, Any]:
    return decrypt_payload(repo, _FERNET_KEY, blob)
