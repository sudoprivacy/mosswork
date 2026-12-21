"""Content-addressed storage in the existing application database."""

from __future__ import annotations

import hashlib

from octop.infra.db.pool import DatabasePool


class SourceObjectRepo:
    max_bytes = 1024**3
    max_count = 65536

    def __init__(self, db: DatabasePool) -> None:
        self.db = db

    def contains(self, digest: str) -> bool:
        with self.db.connect() as conn:
            return bool(
                conn.execute("SELECT 1 FROM source_objects WHERE sha256=?", (digest,)).fetchone()
            )

    def put(self, digest: str, data: bytes) -> None:
        if len(data) > 64 * 1024**2 or hashlib.sha256(data).hexdigest() != digest:
            raise ValueError("immutable_object_corrupt")
        with self.db.transaction() as conn:
            inserted = conn.execute(
                "INSERT INTO source_objects(sha256,content) VALUES(?,?) "
                "ON CONFLICT(sha256) DO NOTHING",
                (digest, data),
            ).rowcount
            if inserted:
                limits = {
                    row[0]: row[1]
                    for row in conn.execute(
                        "SELECT key,value FROM settings WHERE key IN "
                        "('source_objects.max_bytes','source_objects.max_count')"
                    ).fetchall()
                }
                if not conn.execute(
                    "UPDATE source_object_budget SET used_bytes=used_bytes+?,object_count=object_count+1 "
                    "WHERE id=1 AND used_bytes<=? AND object_count<?",
                    (
                        len(data),
                        int(limits.get("source_objects.max_bytes", self.max_bytes)) - len(data),
                        int(limits.get("source_objects.max_count", self.max_count)),
                    ),
                ).rowcount:
                    raise OSError("source_object_quota_exceeded")
            if (
                not inserted
                and not conn.execute(
                    "SELECT 1 FROM source_objects WHERE sha256=? AND content=?", (digest, data)
                ).fetchone()
            ):
                raise ValueError("immutable_object_corrupt")

    def get(self, digest: str, limit: int) -> bytes:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT content FROM source_objects WHERE sha256=? AND length(content)<=?",
                (digest, min(limit, 64 * 1024**2)),
            ).fetchone()
            if not row:
                raise OSError("source_object_unavailable")
            return bytes(row[0])
