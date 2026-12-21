"""Check the database's shared manifests and preserve their external objects."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

from octop.infra.db.pool import DatabasePool, PostgresPool
from octop.infra.db.repos.source_objects import SourceObjectRepo
from octop.infra.users.source_publication_objects import SourceObjects

_LIMIT = 64 * 1024**2


def _assets(item: Any) -> Iterator[str]:
    if isinstance(item, list):
        for value in item:
            yield from _assets(value)
    elif isinstance(item, dict):
        if "sha256" in item and ("size" in item or "media_type" in item):
            yield item["sha256"]
        for value in item.values():
            yield from _assets(value)


def _export(root: Path, heads: list[Any], manifests: list[Any], objects: SourceObjects) -> None:
    def read(key: str) -> bytes:
        if not re.fullmatch("[0-9a-f]{64}", key):
            raise ValueError("invalid source object digest")
        if objects.bucket and (root / key).is_file():
            return (root / key).read_bytes()
        data = objects.download(key, _LIMIT)
        if objects.bucket:
            (root / key).write_bytes(data)
        return data

    if objects.bucket:
        root.mkdir(parents=True, exist_ok=False)
    for head in heads:
        for asset in set(_assets(json.loads(read(head[0])))):
            read(asset)
    for row in manifests:
        tree = json.loads(row[0])
        for item in tree.values() if isinstance(tree, dict) else tree:
            if item is None:
                continue
            full = hashlib.sha256()
            length = 0
            for key in item["chunks"]:
                block = read(key)
                length += len(block)
                full.update(block)
            if length != item["size"] or full.hexdigest() != item["sha256"]:
                raise ValueError("invalid shared file manifest")


def export_objects(root: Path, pool: DatabasePool | None = None) -> str:
    """Return the authoritative backend. Only S3 objects need a separate copy."""
    if pool is None:
        with closing(PostgresPool(os.environ["MOSSWORK_DATABASE_URL"])) as db:
            return export_objects(root, db)
    with pool.connect() as conn:
        topology = conn.execute(
            "SELECT value FROM settings WHERE key='execution.workers'"
        ).fetchone()
        if not topology or not json.loads(topology[0]):
            return ""
        heads = conn.execute(
            "SELECT manifest_sha256 FROM resource_source_heads WHERE manifest_sha256 IS NOT NULL "
            "UNION SELECT digest FROM source_node_shards"
        ).fetchall()
        manifests = conn.execute(
            "SELECT manifest FROM shared_resource_versions UNION ALL "
            "SELECT json_build_array(manifest_json::json)::text FROM knowledge_document_sources"
        ).fetchall()
    objects = SourceObjects(root, SourceObjectRepo(pool))
    _export(root, heads, manifests, objects)
    return "s3" if objects.bucket else "database"


def import_objects(root: Path, pool: DatabasePool | None = None) -> None:
    if not root.exists():
        return
    if pool is None:
        with closing(PostgresPool(os.environ["MOSSWORK_DATABASE_URL"], min_size=0)) as db:
            import_objects(root, db)
        return
    objects = SourceObjects(root, SourceObjectRepo(pool))
    if not objects.bucket:
        raise ValueError("missing S3 bucket for external source objects")
    keys = []
    for item in root.iterdir():
        if (
            item.is_symlink()
            or not item.is_file()
            or item.stat().st_size > _LIMIT
            or hashlib.sha256(item.read_bytes()).hexdigest() != item.name
        ):
            raise ValueError("invalid external source object")
        keys.append(item.name)
    for key in keys:
        objects.upload(key, _LIMIT)
