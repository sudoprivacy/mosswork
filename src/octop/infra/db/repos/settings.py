"""Settings KV store — lightweight key/value pairs backed by SQLite."""

from __future__ import annotations

import json
from typing import Any

from octop.infra.db.pool import DatabasePool


class SettingsRepo:
    _KEY_ACTIVE_MODEL = "active_model"

    def __init__(self, db: DatabasePool):
        self._db = db

    def get(self, key: str) -> str | None:
        with self._db.connect() as conn:
            r = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return r["value"] if r else None

    def set(self, key: str, value: str) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO settings(key, value) VALUES(?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def get_many(self, keys: tuple[str, ...]) -> dict[str, str]:
        if not keys:
            return {}
        placeholders = ",".join("?" for _ in keys)
        with self._db.connect() as conn:
            rows = conn.execute(
                f"SELECT key,value FROM settings WHERE key IN ({placeholders})", keys
            ).fetchall()
        return {row["key"]: row["value"] for row in rows}

    def set_many(self, values: dict[str, str]) -> None:
        """Commit related settings together, leaving unspecified keys unchanged."""
        with self._db.transaction() as conn:
            for key, value in values.items():
                conn.execute(
                    "INSERT INTO settings(key,value) VALUES(?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key, value),
                )

    def publish_plugin_set(self, previous: str | None, revision: str, bundle: str) -> bool:
        """Atomically publish one complete set unless a concurrent editor won."""
        with self._db.transaction() as conn:
            if previous is None:
                changed = conn.execute(
                    "INSERT INTO settings(key,value) VALUES('execution.plugin-target',?) "
                    "ON CONFLICT(key) DO NOTHING",
                    (revision,),
                )
            else:
                changed = conn.execute(
                    "UPDATE settings SET value=? WHERE key='execution.plugin-target' AND value=?",
                    (revision, previous),
                )
            if changed.rowcount != 1:
                return False
            conn.execute(
                "INSERT INTO settings(key,value) VALUES('execution.plugin-bundle',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (bundle,),
            )
            return True

    def update_json_object(self, key: str, fields: dict[str, Any]) -> None:
        """Merge top-level fields atomically, including on the first concurrent save."""
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO settings(key, value) VALUES (?, '{}') ON CONFLICT(key) DO NOTHING",
                (key,),
            )
            lock = " FOR UPDATE" if self._db.dialect == "postgresql" else ""
            row = conn.execute("SELECT value FROM settings WHERE key = ?" + lock, (key,)).fetchone()
            try:
                stored = json.loads(row["value"])
            except (TypeError, ValueError):
                stored = {}
            merged = {**stored, **fields} if isinstance(stored, dict) else fields
            conn.execute(
                "UPDATE settings SET value = ? WHERE key = ?",
                (json.dumps(merged, ensure_ascii=False), key),
            )

    def delete(self, key: str) -> None:
        with self._db.transaction() as conn:
            conn.execute("DELETE FROM settings WHERE key = ?", (key,))

    def control_backup_scheduled(self, schedule: str) -> bool:
        """An acknowledgement is current only while its PG session holds the leader lock."""
        if self._db.dialect != "postgresql":
            return False
        with self._db.connect() as conn:
            return bool(
                conn.execute(
                    "SELECT EXISTS (SELECT 1 FROM pg_locks l JOIN settings s ON "
                    "s.key='control.backup.scheduled' AND s.value=CAST(l.pid AS TEXT)||':'||? "
                    "WHERE l.locktype='advisory' AND l.granted AND l.classid=0 AND l.objid=724035 "
                    "AND l.objsubid=1 AND l.database=(SELECT oid FROM pg_database "
                    "WHERE datname=current_database()))",
                    (schedule,),
                ).fetchone()[0]
            )

    def get_active_model(self) -> tuple[str, str]:
        """Return (provider_name, model_id); empty strings if not set."""
        raw = self.get(self._KEY_ACTIVE_MODEL) or ""
        name, _, model = raw.partition("/")
        return name, model

    def set_active_model(self, provider_name: str, model_id: str) -> None:
        self.set(self._KEY_ACTIVE_MODEL, f"{provider_name}/{model_id}")
