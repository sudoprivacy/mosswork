"""Immutable resource trees. Callers authorize the resource before resolving a version."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from octop.infra.db.repos.execution import ExecutionConflict
from octop.infra.db.services import RepoBundle, SharedServices
from octop.infra.users.source_publication_objects import SourceObjects
from octop.infra.utils.immutable_files import store_object
from octop.infra.utils.paths import PathLayout
from octop.infra.utils.ulid import new_ulid

CHUNK_SIZE = 8 * 1024**2
File = dict[str, Any]
Tree = dict[str, File | None]


def enabled(services: SharedServices | RepoBundle) -> bool:
    return getattr(getattr(services, "db", None), "dialect", None) == "postgresql" and bool(
        services.execution_repo.topology()
    )


def _name(part: str) -> str:
    if part in ("", ".", "..") or any(c in part for c in "/\\:\0"):
        raise ValueError("invalid_resource_path")
    return part


def describe_file(path: Path, upload: Callable[[str, bytes], None] | None = None) -> File:
    if path.is_symlink() or not path.is_file():
        raise ValueError("invalid_resource_file")
    digest = hashlib.sha256()
    size = 0
    chunks = []
    with path.open("rb") as stream:
        before = os.fstat(stream.fileno())
        while block := stream.read(CHUNK_SIZE):
            size += len(block)
            digest.update(block)
            chunks.append(hashlib.sha256(block).hexdigest())
            if upload:
                upload(chunks[-1], block)
        after = os.fstat(stream.fileno())
        if size != before.st_size or after.st_mtime_ns != before.st_mtime_ns:
            raise OSError("resource_file_changed")
    return {"sha256": digest.hexdigest(), "size": size, "chunks": chunks}


def describe_tree(root: Path, describe: Callable[[Path], File] = describe_file) -> Tree:
    if root.is_symlink() or not root.is_dir():
        raise FileNotFoundError("resource_tree_missing")
    files: Tree = {}
    for path in sorted(root.rglob("*")):
        _name(path.name)
        if path.is_symlink():
            raise ValueError("invalid_resource_path")
        files[path.relative_to(root).as_posix()] = None if path.is_dir() else describe(path)
    return files


class SharedResources:
    def __init__(self, services: SharedServices | RepoBundle, root: Path | None = None):
        repos = services.repos if isinstance(services, SharedServices) else services
        self.paths = PathLayout(root) if root else getattr(services, "paths", PathLayout.from_env())
        self.versions = repos.resource_versions
        self.objects = SourceObjects(self.paths.root / ".resource-objects", repos.source_objects)

    def _upload(self, digest: str, data: bytes) -> None:
        store_object(self.objects.root, data)
        self.objects.upload(digest, CHUNK_SIZE)

    def put_file(self, path: Path) -> File:
        return describe_file(path, self._upload)

    def materialize_file(self, manifest: File, dest: Path) -> None:
        size = manifest.get("size")
        chunks = manifest.get("chunks")
        if (
            not isinstance(size, int)
            or size < 0
            or not isinstance(chunks, list)
            or len(chunks) != (size + CHUNK_SIZE - 1) // CHUNK_SIZE
        ):
            raise ValueError("invalid_file_manifest")
        dest.parent.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256()
        fd, name = tempfile.mkstemp(dir=dest.parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                for chunk in chunks:
                    if not isinstance(chunk, str) or not re.fullmatch("[a-f0-9]{64}", chunk):
                        raise ValueError("invalid_object_digest")
                    data = self.objects.read(chunk, CHUNK_SIZE)
                    if len(data) != min(CHUNK_SIZE, size - stream.tell()):
                        raise ValueError("immutable_object_corrupt")
                    digest.update(data)
                    stream.write(data)
                if stream.tell() != size or digest.hexdigest() != manifest.get("sha256"):
                    raise ValueError("immutable_object_corrupt")
            os.replace(name, dest)
        finally:
            Path(name).unlink(missing_ok=True)

    def _base(self, kind: str, key: str) -> Path:
        _name(key)
        if kind == "skill_package":
            return self.paths.skill_packages_dir
        if kind == "published_expert":
            return self.paths.published_experts_dir
        raise ValueError("invalid_resource_kind")

    def version(self, kind: str, key: str) -> str | None:
        return self.versions.current(kind, key)

    def has_history(self, kind: str, key: str) -> bool:
        return self.versions.has_history(kind, key)

    def publish_tree(
        self,
        kind: str,
        key: str,
        root: Path,
        *,
        expected: str | None,
        write: Callable[[Any], None] | None = None,
    ) -> str:
        self._base(kind, key)
        version = new_ulid()
        manifest = json.dumps(
            describe_tree(root, self.put_file), sort_keys=True, separators=(",", ":")
        )
        if not self.versions.switch(kind, key, expected, version, manifest, write):
            raise ExecutionConflict("resource_version_conflict")
        return version

    def withdraw(
        self, kind: str, key: str, *, expected: str, write: Callable[[Any], None] | None = None
    ) -> None:
        if not self.versions.switch(kind, key, expected, None, None, write):
            raise ExecutionConflict("resource_version_conflict")

    def resolve_tree(self, kind: str, key: str, *, version: str | None = None) -> Path:
        base = self._base(kind, key)
        version = version or self.version(kind, key)
        if not version:
            raise FileNotFoundError("shared_resource_missing")
        files: Tree = json.loads(self.versions.manifest(kind, key, version))
        if not isinstance(files, dict):
            raise ValueError("invalid_tree_manifest")
        parent = base / ".versions" / _name(version)
        dest = parent / key
        if any(p.is_symlink() for p in (base, parent.parent, parent, dest)):
            raise ValueError("invalid_resource_path")
        if not dest.exists():
            parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=parent) as staging:
                pending = Path(staging) / key
                pending.mkdir()
                for name, file in files.items():
                    target = pending.joinpath(*(_name(part) for part in name.split("/")))
                    if file is None:
                        target.mkdir(parents=True, exist_ok=True)
                    elif isinstance(file, dict):
                        self.materialize_file(file, target)
                    else:
                        raise ValueError("invalid_file_manifest")
                    # Only the skills subtree is bind-mounted into the sandbox.
                    if (
                        kind == "skill_package"
                        and name.split("/")[0] == "skills"
                        and os.name == "posix"
                    ):
                        target.chmod(0o755 if file is None else 0o644)
                if describe_tree(pending) != files:
                    raise ValueError("invalid_tree_manifest")
                try:
                    pending.rename(dest)
                except OSError:
                    if not dest.is_dir():
                        raise
        if describe_tree(dest) != files:
            raise ValueError("immutable_object_corrupt")
        return dest
