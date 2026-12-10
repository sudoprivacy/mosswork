"""SKILL.md ``mosswork.credential_requirements`` parsing and digests.

A skill only declares *what* it needs (template refs); secrets, URLs and
headers stay out of skill files. The digest folds the requirement list and the
current template policy snapshots together so that either side changing
(re-worded requirement, widened target policy) invalidates stored bindings.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from octop.infra.credentials.models import TargetPolicy
from octop.infra.credentials.policy_digest import canonical_policy_snapshot
from octop.infra.credentials.script_services import SERVICE_FILE, ScriptService, service_metadata
from octop.infra.db.repos.credentials import (
    CredentialBindingRepo,
    CredentialTemplateRepo,
    CredentialTemplateRow,
)
from octop.infra.utils.frontmatter import parse_frontmatter

logger = logging.getLogger(__name__)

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
    """Read ``mosswork.credential_requirements``; malformed data yields []."""
    raw_list: Any = None
    if isinstance(frontmatter, Mapping):
        namespace = frontmatter.get("mosswork")
        if isinstance(namespace, Mapping):
            raw_list = namespace.get("credential_requirements")
    if raw_list is None:
        return []
    if not isinstance(raw_list, list):
        logger.warning("credential_requirements must be a list; ignoring")
        return []
    out: list[CredentialRequirement] = []
    seen: set[str] = set()
    for item in raw_list:
        if not isinstance(item, Mapping):
            logger.warning("credential requirement entry must be a mapping; ignoring")
            continue
        req_id = str(item.get("id") or "").strip()
        template_ref = str(item.get("template_ref") or "").strip()
        if not REQUIREMENT_ID_RE.match(req_id) or not template_ref or req_id in seen:
            logger.warning(
                "invalid credential requirement id=%r template_ref=%r", req_id, template_ref
            )
            continue
        service = item.get("script_service")
        seen.add(req_id)
        out.append(
            CredentialRequirement(
                id=req_id,
                template_ref=template_ref,
                required=bool(item.get("required")),
                service=service if isinstance(service, ScriptService) else None,
            )
        )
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
    from octop.infra.errors import ErrorCode, MossworkError  # noqa: PLC0415

    requirements = parse_credential_requirements(meta)
    if requirement_id is not None:
        chosen = [r for r in requirements if r.id == requirement_id]
        if not chosen:
            raise MossworkError(
                ErrorCode.CREDENTIAL_BINDING_INVALID,
                "requirement not found on this skill",
            )
    else:
        chosen = requirements[:1]
    snapshots = {
        row.template_id: template_snapshot(row)
        for row in template_repo.list()
        if any(r.template_ref == row.template_id for r in chosen)
    }
    digest = requirement_digest(requirements, snapshots)
    template_ref = chosen[0].template_ref if chosen else None
    return template_ref, digest, requirements


def refresh_skill_bindings(
    meta: Mapping[str, Any] | None,
    bindings: CredentialBindingRepo,
    templates: CredentialTemplateRepo,
    agent_id: str,
    slug: str,
) -> int:
    """Compare each active binding to the template snapshot used when it was approved."""
    requirements = parse_credential_requirements(meta)
    by_id = {req.id: req for req in requirements}
    rows = bindings.list_by_consumer(
        consumer_type="agent_skill", consumer_id=slug, agent_id=agent_id
    )
    if not rows:
        return 0
    snapshots = {row.template_id: template_snapshot(row) for row in templates.list()}
    count = 0
    for row in rows:
        if row.status != "active":
            continue
        chosen = (
            by_id.get(row.requirement_id) if row.requirement_id else next(iter(requirements), None)
        )
        ref = chosen.template_ref if chosen else None
        current = requirement_digest(
            requirements, {ref: snapshots[ref]} if ref and ref in snapshots else {}
        )
        if current != row.requirement_digest or (row.requirement_id and not chosen):
            count += bindings.mark_needs_review_if_unchanged(row.binding_id, row.requirement_digest)
    return count
