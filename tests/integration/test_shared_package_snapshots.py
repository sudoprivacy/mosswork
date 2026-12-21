"""Two independent package roots with the same metadata and object store."""

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.skills.documents import execution_skill_sources
from octop.infra.skills.skill_package_store import SkillPackageStore


async def test_cold_read_pin_conflict_corruption_and_withdraw(
    env: tuple[Any, Any, dict[str, str]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("octop.infra.resource_snapshots.enabled", lambda _: True)
    services = env[1].services
    repo = services.skill_package_repo

    def worker(name: str) -> SkillPackageStore:
        return SkillPackageStore(
            services=services, repo=repo, root=tmp_path / name / "skill-packages"
        )

    a, b = worker("a"), worker("b")
    package = a.create(name="shared", description="", created_by="1")
    key = package.id
    assert b.list_skill_summaries(key) == []
    a.write_skill(key, "first", [("SKILL.md", b"version one")])
    version, old = b.snapshots.read(key)
    assert version
    manifest = old / "skills" / "first" / "SKILL.md"
    assert manifest.read_bytes() == b"version one"
    sources = execution_skill_sources(
        SimpleNamespace(skill_catalog_roots=lambda: []), [old / "skills"], b.root
    )
    assert await sources[0][0].adownload_bytes("skills/first/SKILL.md") == b"version one"
    b.write_skill(key, "first", [("SKILL.md", b"version two")])
    assert manifest.read_bytes() == b"version one"
    assert (a.package_skills_dir(key) / "first" / "SKILL.md").read_bytes() == b"version two"
    with pytest.raises(MossworkError) as conflict:
        a.publish_edit(key, old, version)
    assert conflict.value.code == ErrorCode.SHARED_RESOURCE_CHANGED
    current = b.package_skills_dir(key)
    (current / "first" / "SKILL.md").write_bytes(b"corrupt cache")
    with pytest.raises(MossworkError) as broken:
        b.package_skills_dir(key)
    assert broken.value.code == ErrorCode.SHARED_RESOURCE_UNAVAILABLE
    a.delete_skill(key, "first")
    assert repo.get(key).skill_count == 0
    assert b.list_skill_summaries(key) == []
    a.delete_package(key)
    assert repo.get(key) is None
    with pytest.raises(MossworkError):
        b.package_skills_dir(key)
    assert manifest.read_bytes() == b"version one"
