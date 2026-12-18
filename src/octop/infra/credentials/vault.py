"""CredentialVault port and the standalone local encrypted adapter.

Secret bytes live only here (Fernet blob in ``credential_versions`` under the
``credential_fernet`` key). ``resolve_for_broker`` is reserved for
``CredentialBroker``; repositories, routers and the dashboard only ever see
opaque references.
"""

from __future__ import annotations

import hashlib
import logging
from typing import Any, Literal, Protocol

from octop.infra.credentials.crypto import decrypt_payload, encrypt_payload
from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos._base import now_ts
from octop.infra.db.repos.credentials import (
    CredentialTemplateRow,
    TemplateChanged,
    require_active_template,
)
from octop.infra.db.repos.secrets import SecretRepo
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.utils.ulid import new_ulid

logger = logging.getLogger(__name__)

CREDENTIAL_FERNET_KEY = "credential_fernet"
_VAULT_REF_PREFIX = "local:"


class CredentialVault(Protocol):
    def put_version(
        self,
        credential_db_id: int,
        version: int,
        secret_payload: dict[str, Any],
        *,
        advance: CredentialTemplateRow | None = None,
        manual: bool = False,
        invalidate: bool = False,
    ) -> str: ...

    def resolve_for_broker(
        self, vault_ref: str, expected_credential_db_id: int
    ) -> dict[str, Any]: ...

    def retire_version(self, vault_ref: str) -> None: ...

    def field_status(
        self, credential_db_id: int, version: int, keys: list[str]
    ) -> dict[str, bool | None]: ...

    def has_oauth2_token(self, credential_db_id: int, version: int) -> bool | None: ...

    def health(self) -> Literal["ready", "unavailable"]: ...


def _vault_error(action: str = "unavailable", exc: Exception | None = None) -> MossworkError:
    if exc is not None:
        # Never chain: the cause may embed statement text or payload fragments.
        logger.warning("credential vault %s failed: %s: %s", action, type(exc).__name__, exc)
    return MossworkError(ErrorCode.CREDENTIAL_VAULT_UNAVAILABLE, "credential vault unavailable")


def make_vault_ref(credential_version_id: str) -> str:
    return f"{_VAULT_REF_PREFIX}{credential_version_id}"


def parse_vault_ref(vault_ref: str) -> str:
    if not vault_ref.startswith(_VAULT_REF_PREFIX):
        raise _vault_error()
    return vault_ref[len(_VAULT_REF_PREFIX) :]


class LocalEncryptedAdapter:
    """First-release implementation: Fernet blobs in the local database."""

    def __init__(self, db: DatabasePool, secret_repo: SecretRepo) -> None:
        self._db = db
        self._secrets = secret_repo

    def put_version(
        self,
        credential_db_id: int,
        version: int,
        secret_payload: dict[str, Any],
        *,
        advance: CredentialTemplateRow | None = None,
        manual: bool = False,
        invalidate: bool = False,
    ) -> str:
        credential_version_id = new_ulid()
        try:
            blob = encrypt_payload(self._secrets, CREDENTIAL_FERNET_KEY, secret_payload)
            with self._db.transaction() as conn:
                if advance is not None:
                    require_active_template(self._db, conn, advance.template_id, advance.version)
                    now = now_ts()
                    changed = conn.execute(
                        "UPDATE credentials SET current_version=?, rotated_at=?,"
                        " manual_rotated_at=CASE WHEN ? THEN ? ELSE manual_rotated_at END,"
                        " updated_at=? WHERE id=? AND template_id=? AND current_version=? AND status='active'",
                        (
                            version,
                            now,
                            manual,
                            now,
                            now,
                            credential_db_id,
                            advance.template_id,
                            version - 1,
                        ),
                    )
                    if changed.rowcount != 1:
                        raise TemplateChanged
                    if invalidate:
                        conn.execute(
                            "UPDATE credential_bindings SET status='needs_review', updated_at=? WHERE credential_id=? AND status='active'",
                            (now, credential_db_id),
                        )
                conn.execute(
                    "INSERT INTO credential_versions"
                    " (credential_version_id, credential_id, version, secret_blob,"
                    "  fingerprint, created_by, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        credential_version_id,
                        credential_db_id,
                        version,
                        blob,
                        hashlib.sha256(blob).hexdigest(),
                        "vault",
                        now_ts(),
                    ),
                )
        except (MossworkError, TemplateChanged):
            raise
        except Exception as exc:  # fail closed on any storage/crypto failure
            raise _vault_error("put_version", exc) from None
        return make_vault_ref(credential_version_id)

    def resolve_for_broker(self, vault_ref: str, expected_credential_db_id: int) -> dict[str, Any]:
        version_id = parse_vault_ref(vault_ref)
        try:
            with self._db.connect() as conn:
                row = conn.execute(
                    "SELECT credential_id, secret_blob FROM credential_versions"
                    " WHERE credential_version_id = ?",
                    (version_id,),
                ).fetchone()
        except Exception as exc:
            raise _vault_error("resolve", exc) from None
        if row is None or int(row["credential_id"]) != expected_credential_db_id:
            raise _vault_error()
        try:
            return decrypt_payload(self._secrets, CREDENTIAL_FERNET_KEY, bytes(row["secret_blob"]))
        except Exception as exc:
            raise _vault_error("decrypt", exc) from None

    def retire_version(self, vault_ref: str) -> None:
        version_id = parse_vault_ref(vault_ref)
        try:
            with self._db.transaction() as conn:
                conn.execute(
                    "UPDATE credential_versions SET retired_at = ? WHERE credential_version_id = ?",
                    (now_ts(), version_id),
                )
        except Exception as exc:
            raise _vault_error("retire", exc) from None

    def has_oauth2_token(self, credential_db_id: int, version: int) -> bool | None:
        return self.field_status(credential_db_id, version, ["access_token"])["access_token"]

    def field_status(
        self, credential_db_id: int, version: int, keys: list[str]
    ) -> dict[str, bool | None]:
        try:
            with self._db.connect() as conn:
                row = conn.execute(
                    "SELECT secret_blob FROM credential_versions"
                    " WHERE credential_id = ? AND version = ?",
                    (credential_db_id, version),
                ).fetchone()
            if row is None:
                return dict.fromkeys(keys)
            payload = decrypt_payload(
                self._secrets, CREDENTIAL_FERNET_KEY, bytes(row["secret_blob"])
            )
        except Exception as exc:
            logger.warning("credential vault peek failed: %s", type(exc).__name__)
            return dict.fromkeys(keys)
        return {key: bool(payload.get(key)) for key in keys}

    def health(self) -> Literal["ready", "unavailable"]:
        try:
            with self._db.connect() as conn:
                conn.execute("SELECT 1 FROM secrets LIMIT 1").fetchone()
            return "ready"
        except Exception:
            return "unavailable"
