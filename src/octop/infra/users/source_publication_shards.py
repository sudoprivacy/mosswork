"""Read only locally placed drafts. Join package mounts after every owner has reported."""

from __future__ import annotations

import stat
from pathlib import Path, PurePosixPath
from typing import Any

from octop.infra.agents.experts.avatar import AVATAR_RELPATHS, LEGACY_AVATAR_RELPATHS
from octop.infra.agents.experts.catalog import (
    MANIFEST_FILENAME,
    WORKSPACE_MANIFEST_PATH,
    read_workspace_manifest_data,
)
from octop.infra.db.repos.source_publication import SourceConflict
from octop.infra.skills.presentation import (
    SKILL_DISPLAY_METADATA_VERSION,
    apply_skill_presentation,
    skill_display_fields,
)
from octop.infra.skills.skill_package_store import SkillPackageStore
from octop.infra.users.capabilities import capability_records
from octop.infra.users.employee_resources import MANAGEMENT_SKILLS
from octop.infra.users.expert_access import denied
from octop.infra.users.managed_resources import DEFINITION_FILES
from octop.infra.utils.frontmatter import parse_frontmatter
from octop.infra.utils.immutable_files import store_object


async def _entries(workspace: Any, directory: str) -> list[tuple[str, bool]]:
    listing = await workspace.als(directory)
    if listing is None or getattr(listing, "truncated", False):
        raise SourceConflict("resource_source_listing_unavailable")
    return sorted(
        (PurePosixPath(item["path"]).name, bool(item.get("is_dir"))) for item in listing.entries
    )


def _package_summaries(store: SkillPackageStore, package: str) -> list[dict[str, Any]]:
    directory = store.package_skills_dir(package)
    if directory.is_symlink() or directory.parent.is_symlink():
        raise SourceConflict("resource_package_invalid")
    for child in directory.iterdir():
        manifest = child / "SKILL.md"
        if child.is_symlink() or (
            child.is_dir() and (manifest.is_symlink() or not manifest.is_file())
        ):
            raise SourceConflict("resource_package_invalid")
    return store.list_skill_summaries(package)


class NodeCapture:
    def __init__(self, publication: Any) -> None:
        self.publisher = publication
        self.resources = publication.resources
        self.total = 0
        self.count = 0

    def entry(self, path: str, data: bytes) -> dict[str, Any]:
        self.total += len(data)
        self.count += 1
        if (
            len(data) > 64 * 1024**2
            or self.total > self.resources.max_bundle_bytes
            or self.count > 20000
        ):
            raise denied("expert_skills_too_large")
        digest = store_object(self.publisher.root, data)
        return {"path": path, "sha256": digest, "size": len(data)}

    def package_files(self, directory: Path) -> list[dict[str, Any]]:
        pending = [directory]
        files = []
        while pending:
            for child in pending.pop().iterdir():
                if child.name.startswith(".") or child.name in {"node_modules", "__pycache__"}:
                    continue
                mode = child.lstat().st_mode
                if stat.S_ISDIR(mode):
                    pending.append(child)
                elif stat.S_ISREG(mode):
                    with child.open("rb") as stream:
                        files.append(
                            self.entry(
                                child.relative_to(directory).as_posix(),
                                stream.read(64 * 1024**2 + 1),
                            )
                        )
                else:
                    raise SourceConflict("resource_package_invalid")
        if not any(item["path"] == "SKILL.md" for item in files):
            raise SourceConflict("resource_package_invalid")
        return sorted(files, key=lambda item: item["path"])

    async def workspace_files(self, workspace: Any, directory: str) -> list[dict[str, Any]]:
        pending = [""]
        files = []
        while pending:
            prefix = pending.pop()
            for name, is_dir in await _entries(workspace, directory + "/" + prefix):
                if name.startswith(".") or name in {"node_modules", "__pycache__"}:
                    continue
                path = prefix + name
                if is_dir:
                    pending.append(path + "/")
                    if len(pending) > 20000 or path.count("/") > 64:
                        raise denied("expert_skills_too_large")
                else:
                    data = await workspace.adownload_bytes(directory + "/" + path)
                    if data is None:
                        raise SourceConflict("resource_source_file_missing")
                    files.append(await self.resources._read(self.entry, path, data))
        return sorted(files, key=lambda item: item["path"])

    async def expert(self, agent_id: str, info: dict[str, Any]) -> dict[str, Any]:
        row = await self.resources._read(self.resources.services.agent_repo.get, agent_id)
        if not row or row.id != info["instance"]:
            raise SourceConflict("resource_source_changed")
        definition = await self.resources._definition(agent_id)
        skills = {}
        async with self.resources._source_agent(agent_id) as agent:
            workspace = agent.workspace
            top = dict(await _entries(workspace, "."))
            if (set(DEFINITION_FILES) & top.keys()) - definition["files"].keys():
                raise SourceConflict("resource_definition_file_missing")
            system = dict(await _entries(workspace, ".mosswork")) if top.get(".mosswork") else {}
            present = top.keys() | {f".mosswork/{name}" for name in system}
            if (
                present.intersection((*AVATAR_RELPATHS, *LEGACY_AVATAR_RELPATHS))
                and not definition["avatar"]
            ):
                raise SourceConflict("resource_source_avatar_unavailable")
            if (
                present.intersection((MANIFEST_FILENAME, WORKSPACE_MANIFEST_PATH))
                and await read_workspace_manifest_data(workspace) is None
            ):
                raise SourceConflict("resource_source_manifest_invalid")
            for root, kind in workspace.skill_catalog_roots():
                if not await workspace.aexists(root):
                    continue
                for slug, is_dir in await _entries(workspace, root):
                    if not is_dir or slug.startswith(".") or slug in MANAGEMENT_SKILLS:
                        continue
                    directory = f"{root}/{slug}"
                    manifest = await workspace.aread_text(directory + "/SKILL.md", limit=262145)
                    if manifest is None or len(manifest) > 262144:
                        raise SourceConflict("resource_source_manifest_invalid")
                    metadata, _ = parse_frontmatter(manifest)
                    if metadata.get("removed"):
                        continue
                    identity = (
                        f"builtin:{slug}" if kind == "builtin" else f"workspace:{row.id}:{slug}"
                    )
                    summary = apply_skill_presentation(
                        {"name": metadata.get("name") or slug}, metadata
                    )
                    skills[slug] = {
                        "id": identity,
                        "slug": slug,
                        "name": summary.get("display_name") or summary["name"],
                        **skill_display_fields(summary),
                        "description": metadata.get("description") or "",
                        "category": metadata.get("category") or "other",
                        "kind": kind,
                        "source_name": "builtin" if kind == "builtin" else row.name,
                        "expert_ids": [],
                        "_agent_id": agent_id,
                        "_package_id": None,
                        "_path": directory + "/SKILL.md",
                        "_disabled_name": summary["name"],
                        "_published_files": await self.workspace_files(workspace, directory),
                    }
                    if not any(
                        item["path"] == "SKILL.md" for item in skills[slug]["_published_files"]
                    ):
                        raise SourceConflict("resource_source_manifest_invalid")
        return {
            "definition": definition,
            "expert": {
                "agent_id": agent_id,
                "name": row.name,
                "description": row.description,
                "available": True,
                "skill_ids": [],
            },
            "skills": skills,
        }

    async def capture(self, plan: dict[str, Any], node: str) -> dict[str, Any]:
        services = self.resources.services
        store = SkillPackageStore(
            services=services,
            repo=services.skill_package_repo,
            market_repo=services.resource_market_repo,
            root=services.paths.skill_packages_dir,
        )
        packages = {}
        for package, info in plan["packages"].items():
            reader = store
            shared = store.snapshots.shared
            if shared and not await self.resources._read(
                shared.has_history, "skill_package", package
            ):
                # Unmigrated drafts retain their original owner/duplicate checks.
                reader = SkillPackageStore(
                    repo=store.repo,
                    root=store.root,
                    market_repo=store.market_repo,
                    lock_root=store.root,
                )
            elif shared and (info["node"] or min(plan["nodes"])) != node:
                # All workers can read the same version. Only the assigned node publishes it.
                continue
            directory = await self.resources._read(reader.package_skills_dir, package)
            exists = await self.resources._read(directory.is_dir)
            if not exists:
                if info["node"] == node:
                    raise SourceConflict("resource_package_missing")
                continue
            if info["node"] not in (node, None):
                raise SourceConflict("resource_package_owner_conflict")

            items = await self.resources._read(_package_summaries, reader, package)
            if len(items) != info["count"] or any(item.get("corrupt") for item in items):
                raise SourceConflict("resource_package_inventory_changed")
            records = {}
            for item in items:
                slug = item["slug"]
                if slug in MANAGEMENT_SKILLS:
                    continue
                record = {
                    "id": f"package:{package}:{slug}",
                    "slug": slug,
                    "name": item.get("display_name") or item["name"],
                    **skill_display_fields(item),
                    "description": item.get("description") or "",
                    "category": item.get("category") or "other",
                    "kind": "package",
                    "source_name": info["name"],
                    "expert_ids": [],
                    "_package_id": package,
                    "_agent_id": None,
                    "_path": None,
                    "_disabled_name": item["name"],
                }
                record["_published_files"] = await self.resources._read(
                    self.package_files, directory / slug
                )
                records[slug] = record
            packages[package] = records
        experts = {
            agent_id: await self.expert(agent_id, info)
            for agent_id, info in plan["experts"].items()
            if info["node"] == node
        }
        return {
            "packages": packages,
            "experts": experts,
            "skill_display_metadata": SKILL_DISPLAY_METADATA_VERSION,
        }


def merge(
    plan: dict[str, Any], parts: dict[str, Any], max_bytes: int
) -> tuple[dict[str, Any], dict[str, str]]:
    owners: dict[str, str] = {}
    packages = {}
    experts = {}
    for node, part in parts.items():
        expected = {agent for agent, info in plan["experts"].items() if info["node"] == node}
        if set(part["experts"]) != expected:
            raise SourceConflict("resource_source_expert_missing")
        for agent, entry in part["experts"].items():
            if entry["definition"]["source_row_id"] != plan["experts"][agent]["instance"]:
                raise SourceConflict("resource_source_changed")
        experts.update(part["experts"])
        for package, records in part["packages"].items():
            if (
                package in owners
                or package not in plan["packages"]
                or plan["packages"][package]["node"] not in (None, node)
            ):
                raise SourceConflict("resource_package_owner_conflict")
            owners[package] = node
            packages[package] = records
    if packages.keys() != plan["packages"].keys() or experts.keys() != plan["experts"].keys():
        raise SourceConflict("resource_source_inventory_incomplete")
    skills: dict[str, Any] = {}
    catalog_experts = []
    for agent, entry in sorted(experts.items()):
        info = plan["experts"][agent]
        mounted = {
            slug: record for package in info["mounts"] for slug, record in packages[package].items()
        }
        local = entry["skills"]
        selected = {
            **{slug: record for slug, record in local.items() if record["kind"] == "builtin"},
            **mounted,
            **{slug: record for slug, record in local.items() if record["kind"] == "workspace"},
        }
        expert = entry["expert"]
        for slug, record in sorted(selected.items()):
            if slug in info["disabled"] or record["_disabled_name"] in info["disabled"]:
                continue
            identity = record["id"]
            previous = skills.setdefault(identity, {**record, "expert_ids": []})
            if previous["_published_files"] != record["_published_files"]:
                raise SourceConflict("resource_skill_content_conflict")
            previous["expert_ids"].append(agent)
            expert["skill_ids"].append(identity)
        catalog_experts.append(expert)
    for package, records in packages.items():
        if plan["packages"][package]["owned"]:
            for record in records.values():
                skills.setdefault(record["id"], record)
    for record in skills.values():
        record.pop("_disabled_name", None)
    entries = [item for record in skills.values() for item in record["_published_files"]]
    if len(entries) > 20000 or sum(item["size"] for item in entries) > max_bytes:
        raise denied("expert_skills_too_large")
    return {
        "format": "mosswork.source-resources.v3",
        "skill_display_metadata": min(
            (part.get("skill_display_metadata", 0) for part in parts.values()),
            default=SKILL_DISPLAY_METADATA_VERSION,
        ),
        "source_user_id": plan["user"],
        "catalog": {
            "experts": catalog_experts,
            "skills": [skills[key] for key in sorted(skills)] + capability_records(),
            "defaults": [],
        },
        "definitions": {agent: entry["definition"] for agent, entry in experts.items()},
    }, owners
