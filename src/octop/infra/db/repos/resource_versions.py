"""Compare-and-swap the live snapshot and its business metadata together."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from octop.infra.db.pool import DatabasePool


class ResourceVersions:
    def __init__(self, db: DatabasePool) -> None:
        self.db = db

    def has_history(self, kind: str, key: str) -> bool:
        with self.db.connect() as conn:
            return bool(
                conn.execute(
                    "SELECT 1 FROM shared_resource_heads WHERE kind=? AND resource_id=?",
                    (kind, key),
                ).fetchone()
            )

    def current(self, kind: str, key: str) -> str | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT version FROM shared_resource_heads WHERE kind=? AND resource_id=?",
                (kind, key),
            ).fetchone()
            return str(row[0]) if row and row[0] else None

    def manifest(self, kind: str, key: str, version: str) -> str:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT manifest FROM shared_resource_versions WHERE kind=? AND resource_id=? AND version=?",
                (kind, key, version),
            ).fetchone()
            if not row:
                raise FileNotFoundError("shared_resource_missing")
            return str(row[0])

    def switch(
        self,
        kind: str,
        key: str,
        expected: str | None,
        version: str | None,
        manifest: str | None,
        write: Callable[[Any], None] | None,
    ) -> bool:
        with self.db.transaction() as conn:
            inserted = conn.execute(
                "INSERT INTO shared_resource_heads(kind,resource_id) VALUES(?,?) "
                "ON CONFLICT(kind,resource_id) DO NOTHING",
                (kind, key),
            ).rowcount
            if not inserted and expected is None:
                return False
            suffix = " FOR UPDATE" if self.db.dialect == "postgresql" else ""
            row = conn.execute(
                "SELECT version FROM shared_resource_heads WHERE kind=? AND resource_id=?" + suffix,
                (kind, key),
            ).fetchone()
            if not row or row[0] != expected:
                if inserted:
                    conn.execute(
                        "DELETE FROM shared_resource_heads WHERE kind=? AND resource_id=?",
                        (kind, key),
                    )
                return False
            if version is not None:
                conn.execute(
                    "INSERT INTO shared_resource_versions(kind,resource_id,version,manifest,created_at) "
                    "VALUES(?,?,?,?,?)",
                    (kind, key, version, manifest, int(time.time())),
                )
            if write is not None:
                write(conn)
            conn.execute(
                "UPDATE shared_resource_heads SET version=? WHERE kind=? AND resource_id=?",
                (version, kind, key),
            )
            return True
