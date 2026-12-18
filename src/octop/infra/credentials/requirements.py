"""SKILL.md ``mosswork.credential_requirements`` parsing and digests.

A skill only declares *what* it needs (template refs); secrets, URLs and
headers stay out of skill files. The digest folds the requirement list and the
current template policy snapshots together so that either side changing
(re-worded requirement, widened target policy) invalidates stored bindings.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from octop.infra.credentials.builtins import compatible_service
from octop.infra.credentials.models import TargetPolicy
from octop.infra.credentials.policy_digest import canonical_policy_snapshot
from octop.infra.credentials.script_services import SERVICE_FILE, ScriptService, service_metadata
from octop.infra.db.repos.credentials import (
    CredentialBindingRepo,
    CredentialBindingRow,
    CredentialTemplateRepo,
    CredentialTemplateRow,
)
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.utils.frontmatter import parse_frontmatter

REQUIREMENT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


@dataclass(frozen=True)
class CredentialRequirement:
    id: str
    template_ref: str
    required: bool = False
    service: ScriptService | None = None


def parse_credential_requirements(
    frontmatter: Mapping[str, Any] | None,
) -> list[CredentialRequirement]:
    def invalid(field: str) -> MossworkError:
        return MossworkError.localized(
            ErrorCode.CREDENTIAL_BINDING_INVALID,
            details={"field": "mosswork.credential_requirements" + field},
        )

    namespace = (frontmatter or {}).get("mosswork", {})
    if not isinstance(namespace, Mapping):
        raise invalid("")
    entries = namespace.get("credential_requirements", [])
    if not isinstance(entries, list):
        raise invalid("")
    out: list[CredentialRequirement] = []
    seen: set[str] = set()
    for index, item in enumerate(entries):
        loc = f"[{index}]"
        if not isinstance(item, Mapping):
            raise invalid(loc)
        service = item.get("script_service")
        allowed = {"id", "template_ref", "required"}
        if isinstance(service, ScriptService):
            allowed.add("script_service")
        if item.keys() - allowed:
            raise invalid(loc)
        req_id = item.get("id")
        ref = item.get("template_ref")
        required = item.get("required", False)
        if not isinstance(req_id, str) or not REQUIREMENT_ID_RE.fullmatch(req_id) or req_id in seen:
            raise invalid(loc + ".id")
        if not isinstance(ref, str) or not ref.strip():
            raise invalid(loc + ".template_ref")
        if not isinstance(required, bool):
            raise invalid(loc + ".required")
        seen.add(req_id)
        out.append(CredentialRequirement(req_id, ref.strip(), required, service))
    return out


def template_snapshot(row: CredentialTemplateRow) -> dict[str, Any]:
    try:
        policy = TargetPolicy.model_validate_json(row.target_policy_json or "{}")
    except ValidationError:
        policy = TargetPolicy()
    return canonical_policy_snapshot(row.kind, policy)


def requirement_digest(
    requirements: list[CredentialRequirement],
    snapshots: Mapping[str, dict[str, Any]],
) -> str:
    payload = json.dumps(
        {
            "requirements": sorted(
                (
                    {
                        "id": r.id,
                        "template_ref": r.template_ref,
                        "required": r.required,
                        **(
                            {"script_service": r.service.model_dump(exclude_none=True)}
                            if r.service
                            else {}
                        ),
                    }
                    for r in requirements
                ),
                key=lambda r: r["id"],
            ),
            "template_snapshots": dict(snapshots),
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


_SKILL_ROOTS = ("skills", "_builtin_skills")


async def read_skill_metadata(workspace: Any, slug: str) -> Mapping[str, Any] | None:
    """Read a skill's SKILL.md frontmatter (workspace overrides builtin)."""
    for root in _SKILL_ROOTS:
        text = await workspace.aread_text(f"{root}/{slug}/SKILL.md")
        if text is None:
            continue
        meta, _body = parse_frontmatter(text)
        if meta.get("removed"):
            continue
        raw = await workspace.aread_text(f"{root}/{slug}/{SERVICE_FILE}")
        return service_metadata(meta, raw)
    return None


def skill_requirement_info(
    meta: Mapping[str, Any] | None,
    template_repo: Any,
    requirement_id: str | None,
) -> tuple[str | None, str, list[CredentialRequirement]]:
    """Return (template_ref, digest, requirements) for binding/re-check."""
    requirements = parse_credential_requirements(meta)
    chosen = [r for r in requirements if r.id == requirement_id]
    if not chosen:
        raise MossworkError.localized(ErrorCode.CREDENTIAL_BINDING_INVALID)
    snapshots = {
        row.template_id: template_snapshot(row)
        for row in template_repo.list()
        if any(r.template_ref == row.template_id for r in chosen)
    }
    for requirement in chosen:
        if requirement.service and requirement.template_ref in {"shareone-api", "zentao-api"}:
            template = template_repo.get(requirement.template_ref)
            if not template or not compatible_service(requirement.template_ref, template):
                raise MossworkError.localized(ErrorCode.CREDENTIAL_BINDING_INVALID)
    digest = requirement_digest(requirements, snapshots)
    template_ref = chosen[0].template_ref if chosen else None
    return template_ref, digest, requirements


def refresh_skill_bindings(
    meta: Mapping[str, Any] | None,
    bindings: CredentialBindingRepo,
    templates: CredentialTemplateRepo,
    agent_id: str,
    slug: str,
    *,
    legacy_ids: set[str] | None = None,
) -> int:
    """Compare each active binding to the template snapshot used when it was approved."""
    try:
        requirements = parse_credential_requirements(meta)
    except MossworkError:
        requirements = []
    by_id = {req.id: req for req in requirements}
    rows = bindings.list_by_consumer(
        consumer_type="agent_skill", consumer_id=slug, agent_id=agent_id
    )
    if not rows:
        return 0
    snapshots = {row.template_id: template_snapshot(row) for row in templates.list()}
    count = 0
    for row in rows:
        if legacy_ids is not None and (
            row.binding_id not in legacy_ids or row.requirement_id or row.scope_key
        ):
            continue
        if row.status != "active":
            continue
        chosen = (
            by_id.get(row.requirement_id)
            if row.requirement_id
            else requirements[0]
            if len(requirements) == 1
            else None
        )
        ref = chosen.template_ref if chosen else None
        current = requirement_digest(
            requirements, {ref: snapshots[ref]} if ref and ref in snapshots else {}
        )
        if current == row.requirement_digest and chosen and ref in snapshots:
            if row.requirement_id or row.scope_key:
                continue
            if bindings.repair_requirement(row, chosen.id, chosen.template_ref):
                continue
            if bindings.get(row.binding_id) != row:
                continue
        count += bindings.mark_needs_review_if_unchanged(row.binding_id, row.requirement_digest)
    return count


async def runtime_bindings(
    bindings: CredentialBindingRepo,
    templates: CredentialTemplateRepo,
    metadata: Callable[[str, str], Awaitable[Mapping[str, Any] | None]] | None,
    agent: str,
    user: int,
    *,
    slug: str | None = None,
    ids: tuple[str, ...] | None = None,
) -> list[CredentialBindingRow]:
    """Reconcile legacy rows before filtering on a requirement ID."""
    from octop.infra.utils.asyncio import offload

    async def load() -> list[CredentialBindingRow]:
        if slug is not None:
            return await offload(
                bindings.list_by_consumer,
                consumer_type="agent_skill",
                consumer_id=slug,
                agent_id=agent,
            )
        return await offload(bindings.list_by_agent, agent, user_id=user)

    rows = await load()
    pending: dict[str, set[str]] = {}
    for row in rows:
        if (
            row.consumer_type == "agent_skill"
            and row.user_id == user
            and row.status == "active"
            and not row.scope_key
            and not row.requirement_id
            and (ids is None or row.binding_id in ids)
        ):
            pending.setdefault(row.consumer_id, set()).add(row.binding_id)
    if not pending or metadata is None:
        return rows
    for name, keys in pending.items():
        meta = await metadata(agent, name)
        await offload(
            refresh_skill_bindings, meta, bindings, templates, agent, name, legacy_ids=keys
        )
    return await load()


async def refresh_effective_bindings(server: Any, agent_id: str, slug: str) -> None:
    from octop.infra.skills.documents import agent_skill_document
    from octop.infra.utils.asyncio import offload

    services = server.services
    doc = await agent_skill_document(server, agent_id, slug)
    if doc is None and server.app_runtime.agent_registry.workspace_for_agent(agent_id) is None:
        return
    meta = doc.get("service_metadata", doc["frontmatter"]) if doc else None
    count = await offload(
        refresh_skill_bindings,
        meta,
        services.credential_binding_repo,
        services.credential_template_repo,
        agent_id,
        slug,
    )
    if count:
        await offload(
            services.audit_repo.system_event,
            "credential.binding.needs_review",
            target=slug,
            payload=json.dumps({"affected": count, "agent_id": agent_id, "cause": "skill_update"}),
        )
