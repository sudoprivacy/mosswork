"""Fernet payload encryption shared by credential stores.

Generalization of the connector credential helper: the key name is a parameter
so each domain (``connector_fernet``, ``credential_fernet``, …) owns an
independently rotatable key stored in the ``secrets`` table.
"""

from __future__ import annotations

import json
from typing import Any

from cryptography.fernet import Fernet

from octop.infra.db.repos.secrets import SecretRepo


def _get_fernet(repo: SecretRepo, key_name: str) -> Fernet:
    raw = repo.get_or_create(key_name, Fernet.generate_key)
    return Fernet(raw)


def encrypt_payload(repo: SecretRepo, key_name: str, payload: dict[str, Any]) -> bytes:
    f = _get_fernet(repo, key_name)
    return f.encrypt(json.dumps(payload, ensure_ascii=False).encode("utf-8"))


def decrypt_payload(repo: SecretRepo, key_name: str, blob: bytes) -> dict[str, Any]:
    f = _get_fernet(repo, key_name)
    data = json.loads(f.decrypt(blob).decode("utf-8"))
    return data if isinstance(data, dict) else {}
