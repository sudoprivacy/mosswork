"""Content storage for global skill packages."""

from __future__ import annotations

import json
import logging
import shutil
import sqlite3
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any

try:
    from psycopg import errors as pg_errors
except ImportError:  # pragma: no cover - optional PostgreSQL driver
    pg_errors = None  # type: ignore[assignment]

from octop.infra.credentials.declaration_guard import guard_declarations
from octop.infra.credentials.script_services import SERVICE_FILE
from octop.infra.db.repos.resource_market import ResourceMarketRepo
from octop.infra.db.repos.skill_packages import SkillPackageRepo, SkillPackageRow
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.market.skill_titles import chinese_skill_title
from octop.infra.resource_snapshots import ResourceSnapshots
from octop.infra.skills.documents import distribution_source_path, document_fields
from octop.infra.skills.package_lock import package_lock
from octop.infra.skills.presentation import apply_skill_presentation
from octop.infra.skills.skill_packages import (
    SkillPackageError,
    normalize_skill_files,
    validate_skill_slug,
)
from octop.infra.users.identity import User
from octop.infra.utils.frontmatter import parse_frontmatter
from octop.infra.utils.json_file import JsonFileCorruptError, read_json_object
from octop.infra.utils.locale import Locale
from octop.infra.utils.ulid import new_short_id

logger = logging.getLogger(__name__)


COPY_POLICIES = ("snapshot", "lock", "deny")


def normalize_copy_policy(value: object) -> str:
    """Clamp a stored/configured copy policy to the supported set (#770)."""
    text = str(value or "").strip().lower()
    return text if text in COPY_POLICIES else "snapshot"


def is_skill_package_name_conflict(exc: BaseException) -> bool:
    """Return whether a database integrity error violates the package name key."""
    if isinstance(exc, sqlite3.IntegrityError):
        msg = str(exc).lower()
        return "unique" in msg and "skill_packages" in msg and "name" in msg
    if pg_errors is not None and isinstance(exc, pg_errors.UniqueViolation):
        msg = str(exc).lower()
        return "skill_packages" in msg and "name" in msg
    return False


def raise_skill_package_name_taken(name: str) -> None:
    raise MossworkError.localized(
        ErrorCode.SKILL_PACKAGE_NAME_TAKEN,
        name=name,
        details={"name": name},
    )


def _allocate_package_id(repo: SkillPackageRepo) -> str:
    for _ in range(16):
        package_id = new_short_id()
        if repo.get(package_id) is None:
            return package_id
    raise RuntimeError("failed to allocate unique skill package id")


class SkillPackageStore:
    """Keep cluster snapshots immutable, preserving local storage for standalone sites."""

    def __init__(
        self,
        *,
        repo: SkillPackageRepo,
        root: Path,
        lock_root: Path | None = None,
        market_repo: ResourceMarketRepo | None = None,
        services: Any = None,
    ) -> None:
        self.market_repo = market_repo
        self.repo = repo
        self.root = root
        self.lock_root = lock_root or root
        if (
            services is None
            and lock_root is None
            and isinstance(repo, SkillPackageRepo)
            and repo.db.dialect == "postgresql"
        ):
            from octop.infra.db.services import RepoBundle

            services = RepoBundle.from_pool(repo.db)
        self.snapshots = ResourceSnapshots(services, "skill_package", root)

    def create(
        self,
        *,
        name: str,
        description: str,
        created_by: str,
        icon_name: str = "",
        icon_url: str = "",
    ) -> SkillPackageRow:
        package_id = _allocate_package_id(self.repo)
        self.root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=self.root) as temp:
            directory = Path(temp) / package_id
            (directory / "skills").mkdir(parents=True)
            return self.create_staged(
                package_id,
                directory,
                name=name,
                description=description,
                created_by=created_by,
                icon_name=icon_name,
                icon_url=icon_url,
            )

    def create_staged(self, pack_id: str, directory: Path, **metadata: Any) -> SkillPackageRow:
        if self.snapshots.shared:
            return self.snapshots.publish(
                pack_id,
                directory,
                None,
                lambda conn: self.repo.create(id=pack_id, connection=conn, **metadata),
            )
        target = self.root / pack_id
        directory.rename(target)
        try:
            return self.repo.create(id=pack_id, **metadata)
        except BaseException:
            shutil.rmtree(target, ignore_errors=True)
            raise

    def publish_edit(self, pack_id: str, directory: Path, expected: str) -> None:
        stage = SkillPackageStore(repo=self.repo, root=directory.parent, lock_root=self.root)
        count = len(stage.list_skill_summaries(pack_id))
        self.snapshots.publish(
            pack_id,
            directory,
            expected,
            lambda conn: self.repo.update_skill_count(pack_id, count, connection=conn),
        )

    @contextmanager
    def _edit(self, pack_id: str) -> Iterator[Path]:
        version, current = self.snapshots.read(pack_id)
        if version is None:
            yield current
            if self.lock_root == self.root:
                self._update_skill_count(pack_id)
            return
        with tempfile.TemporaryDirectory(dir=self.root) as temporary:
            directory = Path(temporary) / pack_id
            shutil.copytree(current, directory)
            yield directory
            self.publish_edit(pack_id, directory, version)

    def package_skills_dir(self, pack_id: str) -> Path:
        return self.snapshots.read(pack_id)[1] / "skills"

    def market_source(
        self, pack_id: str, *, directory: Path | None = None
    ) -> dict[str, Any] | None:
        """Return the original local release receipt, retained across local edits."""
        path = (directory or self.snapshots.read(pack_id)[1]) / "market-source.json"
        if not path.is_file():
            return None
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else None

    def market_skill_names(
        self, pack_id: str, *, directory: Path | None = None
    ) -> dict[str, str | dict[str, str]]:
        """Resolve each installed skill from its own receipt, including older package locks."""
        if self.market_repo is None:
            return {}
        directory = directory or self.snapshots.read(pack_id)[1]
        try:
            receipt = read_json_object(directory / "market-installations.json")
            if receipt is not None:
                entries = list(receipt["resources"].values())
                deleted = set()
            else:
                legacy = read_json_object(directory / "market-source.json")
                if legacy is None:
                    return {}
                entries = legacy["lock"]
                deleted = set(legacy.get("deleted_slugs", []))
            installed = {entry["version_id"]: entry.get("slug") for entry in entries}
        except (OSError, JsonFileCorruptError, KeyError, TypeError, AttributeError):
            logger.warning("unable to read market skill names for package %s", pack_id)
            return {}

        versions = self.market_repo.skill_names_for_versions(list(installed))
        return {
            slug: {"zh": zh, "en": name} if (zh := chinese_skill_title(version)) else name
            for version, (slug, name) in versions.items()
            if slug not in deleted and installed[version] in (None, slug)
        }

    def skill_document(self, pack_id: str, slug: str) -> dict[str, Any]:
        root = self.package_skills_dir(pack_id) / validate_skill_slug(slug)

        def read(relative: str) -> str | None:
            file = root / relative
            if root.is_symlink() or not file.resolve().is_relative_to(root.resolve()):
                raise SkillPackageError("invalid skill document path")
            return file.read_bytes().decode("utf-8") if file.is_file() else None

        raw = read("SKILL.md")
        if raw is None:
            raise FileNotFoundError("SKILL.md")
        path = distribution_source_path(slug, raw)
        return document_fields(raw, path, read(path) if path else None, services=read(SERVICE_FILE))

    def list_skill_summaries(
        self,
        pack_id: str,
        *,
        locale: Locale | None = None,
    ) -> list[dict[str, Any]]:
        skills_dir = self.package_skills_dir(pack_id)
        if not skills_dir.is_dir():
            return []

        market_names = self.market_skill_names(pack_id, directory=skills_dir.parent)
        summaries: list[dict[str, Any]] = []
        for skill_dir in sorted(skills_dir.iterdir()):
            if not skill_dir.is_dir() or skill_dir.is_symlink():
                continue
            manifest = skill_dir / "SKILL.md"
            try:
                text = manifest.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                from octop.infra.utils.utf8_text import repair_skill_manifest_file

                repaired = None if self.snapshots.shared else repair_skill_manifest_file(manifest)
                if repaired is None:
                    logger.warning(
                        "skipping package skill %s/%s: SKILL.md is not valid UTF-8",
                        pack_id,
                        skill_dir.name,
                    )
                    summaries.append(
                        {
                            "slug": skill_dir.name,
                            "name": skill_dir.name,
                            "description": "",
                            "path": f"skills/{skill_dir.name}/SKILL.md",
                            "kind": "package",
                            "package_id": pack_id,
                            "enabled": False,
                            "corrupt": True,
                            "error": "invalid_utf8",
                        }
                    )
                    continue
                text = repaired
                row = self.repo.get(pack_id)
                if row is not None:
                    # Read-time UTF-8 repair is a draft mutation too. The DB
                    # trigger makes source publication observe it on the next pass.
                    self.repo.update_skill_count(pack_id, row.skill_count)
            except OSError:
                continue
            metadata, _ = parse_frontmatter(text)
            if metadata.get("removed"):
                continue
            summary: dict[str, Any] = {
                "slug": skill_dir.name,
                "name": str(metadata.get("name") or skill_dir.name),
                "description": str(metadata.get("description") or ""),
                "path": f"skills/{skill_dir.name}/SKILL.md",
                "kind": "package",
                "package_id": pack_id,
            }
            summaries.append(
                apply_skill_presentation(
                    summary, metadata, locale=locale, market_name=market_names.get(skill_dir.name)
                )
            )
        return summaries

    def write_skill(
        self,
        pack_id: str,
        slug: str,
        files: list[tuple[str, bytes]],
        *,
        overwrite: bool = True,
    ) -> None:
        try:
            safe_slug = validate_skill_slug(slug)
            normalized_files = normalize_skill_files(files)
        except SkillPackageError as exc:
            raise MossworkError(ErrorCode.SLASH_BAD_ARGS, str(exc)) from exc
        guard = (
            guard_declarations(self.root, self.repo, [normalized_files])
            if self.lock_root == self.root
            else nullcontext()
        )
        with package_lock(self.lock_root, pack_id), guard, self._edit(pack_id) as directory:
            skill_dir = directory / "skills" / safe_slug
            if self.lock_root == self.root and self.repo.get(pack_id) is None:
                raise MossworkError.localized(ErrorCode.SKILL_PACKAGE_NOT_FOUND)
            if not overwrite and (skill_dir / "SKILL.md").is_file():
                raise MossworkError.localized(
                    ErrorCode.SKILL_ALREADY_EXISTS, name=safe_slug, details={"name": safe_slug}
                )
            shutil.rmtree(skill_dir, ignore_errors=True)
            skill_dir.mkdir(parents=True, exist_ok=True)
            for relative_path, content in normalized_files:
                path = skill_dir / relative_path
                if relative_path.endswith("/"):
                    # Empty directory marker ("ai/"): recreate the folder, write nothing.
                    path.mkdir(parents=True, exist_ok=True)
                    continue
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)

    def delete_skill(self, pack_id: str, slug: str) -> None:
        try:
            safe_slug = validate_skill_slug(slug)
        except SkillPackageError as exc:
            raise MossworkError(ErrorCode.SLASH_BAD_ARGS, str(exc)) from exc
        from octop.infra.utils.json_file import read_json_object, write_json_atomic

        with package_lock(self.lock_root, pack_id), self._edit(pack_id) as directory:
            skill_dir = directory / "skills" / safe_slug
            receipt_path = directory / "market-installations.json"
            receipt = read_json_object(receipt_path)
            legacy_path = directory / "market-source.json"
            legacy = read_json_object(legacy_path) if receipt is None else None
            if receipt is not None:
                for resource_id, entry in list(receipt["resources"].items()):
                    if entry["slug"] == safe_slug:
                        del receipt["resources"][resource_id]
                        receipt["roots"].pop(resource_id, None)
                write_json_atomic(receipt_path, receipt)
            elif legacy is not None:
                legacy["deleted_slugs"] = sorted(set(legacy.get("deleted_slugs", [])) | {safe_slug})
                write_json_atomic(legacy_path, legacy)
            shutil.rmtree(skill_dir, ignore_errors=True)

    def delete_package(self, pack_id: str) -> None:
        with package_lock(self.lock_root, pack_id):
            if self.snapshots.shared:
                self.snapshots.withdraw(
                    pack_id, lambda conn: self.repo.delete(pack_id, connection=conn)
                )
                return
            self.repo.delete(pack_id)
            shutil.rmtree(self.root / pack_id, ignore_errors=True)

    def assert_can_mutate(self, row: SkillPackageRow, user: User) -> None:
        if self.can_mutate(row, user):
            return
        raise MossworkError(
            ErrorCode.FORBIDDEN, "skill package can only be modified by its creator"
        )

    def can_copy(self, row: SkillPackageRow, user: User) -> bool:
        """Whether *user* may copy this package's skills into a workspace (#770)."""
        return self.can_mutate(row, user) or normalize_copy_policy(row.copy_policy) != "deny"

    def assert_can_copy(self, row: SkillPackageRow, user: User) -> None:
        if self.can_copy(row, user):
            return
        raise MossworkError(
            ErrorCode.SKILL_PACKAGE_COPY_DENIED,
            f"skill package {row.id!r} does not allow copying",
        )

    def can_mutate(self, row: SkillPackageRow, user: User) -> bool:
        return user.is_admin or str(user.id) == row.created_by

    def _update_skill_count(self, pack_id: str) -> None:
        self.repo.update_skill_count(pack_id, len(self.list_skill_summaries(pack_id)))
