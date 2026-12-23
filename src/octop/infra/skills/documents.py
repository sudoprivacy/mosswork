"""Original skill documents for display, including older distribution archives."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from deepagents.backends import FilesystemBackend
from moss_harness.backends.workspace import BackendWorkspace

from octop.infra.credentials.script_services import SERVICE_FILE, service_metadata
from octop.infra.utils.asyncio import offload
from octop.infra.utils.frontmatter import parse_frontmatter


def distribution_source_path(slug: str, raw: str) -> str | None:
    """Recognize the old distribution layout without following author-supplied URLs."""
    marker = "](references/mosswork-distribution.md)"
    if marker not in raw or not re.fullmatch(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*", slug):
        return None
    path = f"assets/{slug}/SKILL.md"
    _, body = parse_frontmatter(raw)
    if (
        body.lstrip().startswith(
            ("本资源的原版技能入口是 [SKILL.md](", "本条目离线提供原版说明、脚本和素材。入口为 [")
        )
        and body.count("](") == 2
        and f"]({path})" in body
        and marker in body
    ):
        return path
    return None


def document_fields(
    raw: str, path: str | None = None, original: str | None = None, *, services: str | None = None
) -> dict[str, Any]:
    frontmatter, body = parse_frontmatter(raw)
    fields = {"raw": raw, "frontmatter": frontmatter, "body": body}
    if services is not None:
        fields["service_metadata"] = service_metadata(frontmatter, services)
    if path and original:
        metadata, content = parse_frontmatter(original)
        fields["original_document"] = {
            "path": path,
            "raw": original,
            "body": content,
            "frontmatter": metadata,
        }
    return fields


def execution_skill_sources(
    workspace: Any, extra: Any, packages_root: Path | None
) -> list[tuple[Any, str]]:
    roots = workspace.skill_catalog_roots()
    sources = [(workspace, root) for root, kind in reversed(roots) if kind == "workspace"]
    extra = extra or []
    for entry in reversed([extra] if isinstance(extra, (str, Path)) else extra):
        path = Path(entry)
        # Configured installed packages have their own read root, outside the
        # agent workspace. Only use the administrator's package store here.
        if (
            packages_root
            and path.name == "skills"
            and (
                path.parent.parent == packages_root
                or path.parent.parent.parent == packages_root / ".versions"
            )
        ):
            if path.resolve() != path or not path.is_dir():
                raise ValueError("invalid_package_skill_root")
            package = BackendWorkspace(
                FilesystemBackend(root_dir=path.parent, virtual_mode=True), path.parent
            )
            sources.append((package, "skills"))
        else:
            root, _ = workspace.skill_catalog_roots(extra=entry)[-1]
            sources.append((workspace, root))
    sources.extend((workspace, root) for root, kind in reversed(roots) if kind == "builtin")
    return sources


async def agent_skill_document(server: Any, agent_id: str, slug: str) -> dict[str, Any] | None:
    """Resolve the employee publication, working copy, mounted package or builtin used by this expert."""
    from octop.infra.agents.manager import skill_package_ids_list, skills_disabled_set
    from octop.infra.skills.skill_package_store import SkillPackageStore
    from octop.infra.skills.skill_packages import SkillPackageError, validate_skill_slug

    try:
        slug = validate_skill_slug(slug)
    except SkillPackageError:
        return None
    registry = server.app_runtime.agent_registry
    resources = getattr(server, "employee_resources", None)
    if resources is not None and (
        instance := await offload(resources.access.repo.instance, agent_id)
    ):
        doc = await resources.skill_document(instance["user_id"], agent_id, slug)
        return {**doc, "kind": "workspace", "enabled": True}
    cfg = registry.get_config(agent_id)
    ws = registry.workspace_for_agent(agent_id)
    if ws is None:
        return None

    def result(doc: dict[str, Any], kind: str) -> dict[str, Any]:
        disabled = skills_disabled_set(cfg)
        return {
            **doc,
            "kind": kind,
            "enabled": slug not in disabled and doc["frontmatter"].get("name") not in disabled,
        }

    for root, kind in (("skills", "workspace"), ("_builtin_skills", "builtin")):
        if kind == "builtin":
            packages = skill_package_ids_list(cfg)
            if packages:
                store = SkillPackageStore(
                    services=server.services,
                    repo=server.services.skill_package_repo,
                    market_repo=server.services.resource_market_repo,
                    root=server.paths.skill_packages_dir,
                )
                for package in reversed(packages):
                    try:
                        doc = await offload(store.skill_document, package, slug)
                    except FileNotFoundError:
                        continue
                    if not doc["frontmatter"].get("removed"):
                        names = await offload(store.market_skill_names, package)
                        if slug in names:
                            doc["market_display_name"] = names[slug]
                        return result(doc, "package")
        directory = f"{root}/{slug}"
        raw = await ws.aread_text(directory + "/SKILL.md")
        if raw is None or parse_frontmatter(raw)[0].get("removed"):
            continue
        path = distribution_source_path(slug, raw)
        original = await ws.aread_text(f"{directory}/{path}") if path else None
        services = await ws.aread_text(f"{directory}/{SERVICE_FILE}")
        return result(document_fields(raw, path, original, services=services), kind)
    return None
