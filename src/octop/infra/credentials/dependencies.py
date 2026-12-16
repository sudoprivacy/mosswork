"""Credential template references in stored skill declarations."""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import Any

from octop.infra.credentials.declaration_guard import declaration_keys
from octop.infra.credentials.script_services import SERVICE_FILE
from octop.infra.skills.documents import document_fields
from octop.infra.skills.skill_package_store import SkillPackageStore
from octop.infra.utils.asyncio import offload


def _packages(store: SkillPackageStore, key: str) -> int:
    count = 0
    for package in store.repo.list_all():
        entries = store.list_skill_summaries(package.id)
        if len(entries) < package.skill_count:
            raise ValueError("incomplete skill package")
        for entry in entries:
            count += key in declaration_keys(store.skill_document(package.id, entry["slug"]))
    return count


async def count_references(server: Any, key: str) -> int:
    services = server.services
    registry = server.app_runtime.agent_registry
    store = SkillPackageStore(
        repo=services.skill_package_repo, root=server.paths.skill_packages_dir
    )
    count = await offload(_packages, store, key)
    resources = server.employee_resources
    for agent in await offload(services.repos.agent_repo.list_all, include_disabled=True):
        aid = agent.agent_id
        if resources and (instance := await offload(resources.access.repo.instance, aid)):
            records = await resources.allowed_skill_records(instance["user_id"], aid)
            for record in records:
                files = dict(await resources.files(record))
                doc = document_fields(
                    files["SKILL.md"].decode(),
                    services=files[SERVICE_FILE].decode() if SERVICE_FILE in files else None,
                )
                count += key in declaration_keys(doc)
            continue
        ws = await offload(registry.workspace_for_agent, aid)
        if ws is None:
            raise ValueError("unavailable workspace")
        for root in dict.fromkeys(path for path, _ in ws.skill_catalog_roots()):
            listing = await ws.als(root)
            if listing is None:
                if await offload(ws.exists, root):
                    raise ValueError("unreadable skills")
                continue
            for item in listing.entries:
                if not item.get("is_dir"):
                    continue
                slug = PurePosixPath(item["path"].replace(chr(92), "/")).name
                directory = f"{root}/{slug}"
                raw = await ws.aread_text(directory + "/SKILL.md")
                if raw is None:
                    if await offload(ws.exists, directory + "/SKILL.md"):
                        raise ValueError("unreadable skill")
                    continue
                path = f"{directory}/{SERVICE_FILE}"
                extra = await ws.aread_text(path)
                if extra is None and await offload(ws.exists, path):
                    raise ValueError("unreadable service declaration")
                count += key in declaration_keys(document_fields(raw, services=extra))
    return count
