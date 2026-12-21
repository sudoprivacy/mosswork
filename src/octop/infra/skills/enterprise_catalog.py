"""Read reusable skill instructions from the same sources as mosswork experts."""

from __future__ import annotations

import json
import logging
import re
from contextlib import AsyncExitStack
from importlib.resources import files
from typing import Any

from moss_harness.builtin.templates import iter_builtin_skills

from octop.infra.agents.builtin_skills import RETIRED_BUILTIN_SKILLS
from octop.infra.agents.experts.catalog import read_text_file_contents
from octop.infra.backend.isolation import isolation_enabled
from octop.infra.errors import MossworkError
from octop.infra.market.expert_installation import LocalExpertMarket
from octop.infra.market.skill_titles import market_skill_title
from octop.infra.skills.presentation import apply_skill_presentation
from octop.infra.skills.skill_package_store import SkillPackageStore
from octop.infra.users.expert_access import ExpertAccess
from octop.infra.users.managed_resources import DEFINITION_FILES
from octop.infra.users.permissions import user_has_permission
from octop.infra.utils.asyncio import offload
from octop.infra.utils.frontmatter import parse_frontmatter

logger = logging.getLogger(__name__)


def market_display_name(manifest: dict[str, Any]) -> str:
    name = str(manifest["name"]).strip()
    if not name or re.search(r"</?[a-zA-Z][^>]*>|\{\{.+?\}\}", name):
        return str(manifest["slug"])
    return name


def skill_choices(server: Any, user: Any, selected: set[str]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []

    def add(ref: str, group: str, slug: str, raw: str) -> None:
        meta, body = parse_frontmatter(raw)
        if meta.get("removed") or not body.strip():
            return
        label = apply_skill_presentation(
            {"name": meta.get("name") or slug, "description": meta.get("description") or ""},
            meta,
            locale="zh",
        )
        item = {
            "ref": ref,
            "group": group,
            "name": label["name"],
            "description": str(label.get("description") or "")[:240],
            "kind": "skill",
        }
        if ref in selected:
            item["instruction"] = body
        items.append(item)

    for _, path, content, _ in iter_builtin_skills("zh"):
        slug, _, filename = path.partition("/")
        if filename == "SKILL.md" and slug not in RETIRED_BUILTIN_SKILLS:
            add(f"builtin/{slug}", "内置技能", slug, content.decode())
    for entry in files("octop.infra.agents.builtin_skills").iterdir():
        manifest = entry.joinpath("SKILL.md")
        if entry.is_dir() and manifest.is_file():
            add(
                f"builtin/{entry.name}", "内置技能", entry.name, manifest.read_text(encoding="utf8")
            )

    catalog = server.expert_catalog
    for summary in catalog.list_summaries() if catalog else ():
        expert = catalog.get(summary.id)
        if not expert or not catalog.is_bundled(summary.id):
            continue
        prompt_paths = [p for p in expert.prompt_files if p in expert.files]
        if prompt_paths:
            ref = f"expert/{summary.id}"
            item = {
                "ref": ref,
                "name": summary.label_zh,
                "description": summary.description_zh[:240],
                "group": "专家指令",
                "kind": "expert",
            }
            if ref in selected:
                item["instruction"] = "\n\n".join(
                    f["content"] for f in catalog.read_file_contents(summary.id, paths=prompt_paths)
                )
            items.append(item)
        paths = [
            p
            for p in expert.files
            if p.startswith("skills/") and p.endswith("/SKILL.md") and len(p.split("/")) == 3
        ]
        for source in catalog.read_file_contents(summary.id, paths=paths):
            slug = source["name"].split("/")[1]
            add(f"expert-skill/{summary.id}/{slug}", summary.label_zh, slug, source["content"])

    if user_has_permission(user, "skill_packages"):
        store = SkillPackageStore(
            services=server.services,
            repo=server.services.skill_package_repo,
            market_repo=server.services.resource_market_repo,
            root=server.paths.skill_packages_dir,
        )
        for package in store.repo.list_all():
            if not store.can_copy(package, user):
                continue
            for skill in store.list_skill_summaries(package.id, locale="zh"):
                if skill.get("corrupt"):
                    continue
                slug = skill["slug"]
                ref = f"package/{package.id}/{slug}"
                item = {
                    "ref": ref,
                    "group": package.name,
                    "name": skill["name"],
                    "description": str(skill.get("description") or "")[:240],
                    "kind": "skill",
                }
                if ref in selected:
                    path = store.package_skills_dir(package.id) / slug / "SKILL.md"
                    if path.is_symlink() or not path.is_file():
                        continue
                    meta, body = parse_frontmatter(path.read_text(encoding="utf8"))
                    if meta.get("removed") or not body.strip():
                        continue
                    item["instruction"] = body
                items.append(item)
    return items


def _market_item(kind: str, row: dict[str, Any]) -> dict[str, Any]:
    manifest = json.loads(row["manifest_json"])
    version = row["version_id"]
    return {
        "ref": f"market-{kind}/{version}",
        "kind": kind,
        "name": market_skill_title(version, market_display_name(manifest), "zh"),
        "description": manifest["description"][:240],
        "slug": manifest["slug"],
        "icon_url": f"/api/resources/icons/{kind}/{version}" if manifest.get("icon_path") else "",
        "group": "资源市场",
        "version": row["version"],
    }


def market_page(server: Any, user: Any, kind: str, offset: int, query: str) -> dict[str, Any]:
    if not user_has_permission(user, "skill_packages" if kind == "skill" else "experts"):
        return {"items": [], "more": False}
    repo = server.services.resource_market_repo
    size = 18
    rows = repo.catalog(kind, offset=offset, limit=size + 1, query=query)
    return {"items": [_market_item(kind, row) for row in rows[:size]], "more": len(rows) > size}


def market_choices(
    server: Any,
    user: Any,
    selected: set[str],
    *,
    include_market: bool = True,
    resolve: bool = False,
) -> list[dict[str, Any]]:
    """Use deployment-local recommended releases and keep selected older releases resolvable."""
    market = LocalExpertMarket(server.services)
    result = []
    for kind, permission in (("expert", "experts"), ("skill", "skill_packages")):
        if not user_has_permission(user, permission):
            continue
        prefix = f"market-{kind}/"
        offset = 0
        versions: dict[str, dict[str, Any]] = {}
        while include_market:
            rows = market.repo.catalog(kind, offset=offset, limit=250)
            versions.update((row["version_id"], row) for row in rows)
            if len(rows) < 250:
                break
            offset += len(rows)
        for ref in selected:
            if ref.startswith(prefix) and ref[len(prefix) :] not in versions:
                row = market.repo.version(ref[len(prefix) :])
                resource = market.repo.resource(row["resource_id"]) if row else None
                if row and resource and resource["listed"] and resource["kind"] == kind:
                    versions[row["version_id"]] = row
        for version, row in versions.items():
            ref = prefix + version
            item = _market_item(kind, row)
            if ref in selected and (include_market or resolve):
                _, fileset = market.installation_content(version, kind=kind)
                fragments = [fileset[p].decode() for p in DEFINITION_FILES if p in fileset]
                fragments.extend(
                    parse_frontmatter(raw.decode())[1]
                    for path, raw in fileset.items()
                    if path.startswith("skills/") and path.endswith("/SKILL.md")
                )
                item["instruction"] = "\n\n".join(fragments)
            result.append(item)
    if user_has_permission(user, "experts"):
        for expert in server.services.published_expert_repo.list_all():
            ref = f"published-expert/{expert.id}"
            item = {
                "ref": ref,
                "name": expert.name,
                "description": expert.description[:240],
                "group": "已发布专家",
                "kind": "expert",
            }
            if ref in selected:
                from octop.infra.agents.experts.published_creation import published_snapshot_dir

                directory = published_snapshot_dir(server.services, expert.id)
                item["instruction"] = "\n\n".join(
                    entry["content"]
                    for entry in read_text_file_contents(directory, list(DEFINITION_FILES))
                )
                if not item["instruction"].strip():
                    continue
            result.append(item)
    return result


async def catalog_choices(
    server: Any, user: Any, refs: set[str], category: str, include_tool_schemas: bool
) -> tuple[list[dict[str, Any]], list[str], bool]:
    """Load only the sources required by the current tab or binding selection."""
    if category == "connector":
        return [], [], True
    if category == "workspace":
        workspace, unavailable = await owned_expert_choices(server, user, set())
        return workspace, unavailable, False
    resolve = category == "resolve"
    sources = {ref.partition("/")[0] for ref in refs}
    items: list[dict[str, Any]] = []
    unavailable: list[str] = []
    if not resolve or sources & {"builtin", "expert", "expert-skill", "package"}:
        items = await offload(skill_choices, server, user, refs)
    if not resolve or sources & {"market-skill", "market-expert", "published-expert"}:
        items.extend(
            await offload(
                market_choices,
                server,
                user,
                refs,
                include_market=category == "all",
                resolve=resolve,
            )
        )
    if category == "all" or sources & {"owned-expert", "workspace-skill"}:
        owned, unavailable = await owned_expert_choices(server, user, refs)
        items.extend(owned)
    elif category in {"picker", "expert"}:
        owned, unavailable = await owned_expert_choices(server, user, refs, summaries_only=True)
        items.extend(owned)
    if category in {"skill", "expert"}:
        return [i for i in items if i["kind"] == category], unavailable, False
    if resolve:
        items = [i for i in items if i["ref"] in refs]
    return (
        items,
        unavailable,
        category == "all" or include_tool_schemas or bool(sources & {"connector", "tool"}),
    )


async def owned_expert_choices(
    server: Any, user: Any, selected: set[str], *, summaries_only: bool = False
) -> tuple[list[dict[str, Any]], list[str]]:
    """Read owned expert definitions and installed workspace skills through their normal workspace."""
    items: list[dict[str, Any]] = []
    unavailable: list[str] = []
    access = ExpertAccess(server.services)
    if not user_has_permission(user, "experts") or await offload(access.assigned_only, user.id):
        return items, unavailable
    registry = server.app_runtime.agent_registry
    rows = await offload(server.services.agent_repo.list_by_user, user.id, include_disabled=False)
    for row in rows:
        if row.kind != "expert" or await offload(access.repo.instance, row.agent_id):
            continue
        ref = f"owned-expert/{row.agent_id}"
        expert = {
            "ref": ref,
            "name": row.name,
            "description": (row.description or "")[:240],
            "group": "我的专家",
            "kind": "expert",
        }
        if summaries_only:
            items.append(expert)
            continue
        if (
            selected
            and ref not in selected
            and not any(r.startswith(f"workspace-skill/{row.agent_id}/") for r in selected)
        ):
            continue
        try:
            async with AsyncExitStack() as stack:
                if isolation_enabled():
                    workspace = await stack.enter_async_context(
                        registry.source_workspace(row.agent_id)
                    )
                else:
                    workspace = await offload(registry.workspace_for_agent, row.agent_id)
                if workspace is None:
                    unavailable.append(row.name)
                    continue
                if ref in selected:
                    parts = [row.system_prompt] if row.system_prompt else []
                    for filename in DEFINITION_FILES:
                        content = await workspace.aread_text(filename)
                        if content:
                            parts.append(content)
                    expert["instruction"] = "\n\n".join(parts)
                if ref not in selected or expert["instruction"].strip():
                    items.append(expert)
                summaries = await registry.list_skill_summaries(
                    row.agent_id, workspace=workspace, locale="zh"
                )
                for skill in summaries:
                    if (
                        skill.get("kind") != "workspace"
                        or skill.get("corrupt")
                        or not skill.get("enabled", True)
                    ):
                        continue
                    slug = skill["slug"]
                    skill_ref = f"workspace-skill/{row.agent_id}/{slug}"
                    item = {
                        "ref": skill_ref,
                        "kind": "skill",
                        "group": "我的专家 · " + row.name,
                        "name": skill["name"],
                        "description": str(skill.get("description") or "")[:240],
                    }
                    if skill_ref in selected:
                        raw = await workspace.aread_text(f"skills/{slug}/SKILL.md")
                        if not raw:
                            continue
                        meta, instruction = parse_frontmatter(raw)
                        if meta.get("removed") or not instruction.strip():
                            continue
                        item["instruction"] = instruction
                    items.append(item)
        except (MossworkError, OSError, RuntimeError) as exc:
            logger.warning(
                "Cannot read enterprise source expert %s (%s)", row.agent_id, type(exc).__name__
            )
            unavailable.append(row.name)
    return items, unavailable
