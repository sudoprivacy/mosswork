"""Coordinate credential declaration writes with template dependency scans."""

from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator, Iterable, Iterator
from contextlib import ExitStack, asynccontextmanager, contextmanager
from pathlib import Path
from typing import Any

import anyio

from octop.infra.credentials.requirements import parse_credential_requirements
from octop.infra.credentials.script_services import SERVICE_FILE
from octop.infra.credentials.service import conflict
from octop.infra.db.repos.skill_packages import SkillPackageRepo
from octop.infra.skills.documents import document_fields
from octop.infra.skills.package_lock import file_lock


def declaration_keys(doc: dict[str, Any]) -> set[str]:
    meta = doc.get("service_metadata", doc["frontmatter"])
    if meta.get("removed"):
        return set()
    if not doc["frontmatter"] and "credential_requirements" in doc["raw"]:
        raise ValueError("unreadable credential declaration")
    raw = meta.get("mosswork", {}).get("credential_requirements", [])
    requirements = parse_credential_requirements(meta)
    if not isinstance(raw, list) or len(requirements) != len(raw):
        raise ValueError("invalid credential declaration")
    return {req.template_ref for req in requirements}


@contextmanager
def guard_declarations(
    root: Path,
    repo: SkillPackageRepo | None,
    groups: Iterable[Iterable[tuple[str, bytes]]] = (),
    *,
    template: str | None = None,
) -> Iterator[None]:
    keys = {template} if template else set()
    try:
        for files in groups:
            data = {name.casefold(): value for name, value in files}
            raw = data.get("skill.md", b"")
            if SERVICE_FILE not in data and b"credential_requirements" not in raw:
                continue
            services = data[SERVICE_FILE].decode() if SERVICE_FILE in data else None
            keys.update(declaration_keys(document_fields(raw.decode(), services=services)))
    except (ValueError, TypeError, AttributeError) as exc:
        raise conflict("template_unchecked") from exc
    with ExitStack() as locks:
        for key in sorted(keys):
            directory = root.parent / f".{root.name}-locks"
            try:
                directory.mkdir(parents=True, exist_ok=True)
                path = directory / ("template-" + hashlib.sha256(key.encode()).hexdigest())
                locks.enter_context(file_lock(path, blocking=False))
            except OSError as exc:
                raise conflict("template_unchecked") from exc
            # Packages may precede initial template creation. A retired ID stays reserved.
            if repo is not None and repo.template_status(key) not in (None, "active"):
                raise conflict("template_not_active")
        yield


@asynccontextmanager
async def async_guard(
    root: Path,
    repo: SkillPackageRepo | None,
    groups: Iterable[Iterable[tuple[str, bytes]]] = (),
    *,
    template: str | None = None,
) -> AsyncIterator[None]:
    guard = guard_declarations(root, repo, groups, template=template)
    with ExitStack() as stack:
        await anyio.to_thread.run_sync(stack.enter_context, guard)
        yield
