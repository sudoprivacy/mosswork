"""Create a reviewable document from an author's generalization of a local observation."""

from __future__ import annotations

import json
import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from octop.infra.market.packages import SEMVER, SLUG, invalid
from octop.infra.market.service import ResourceMarket, package_archive


class SkillProposal(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    id: str = Field(min_length=1, max_length=255)
    revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    template: str = Field(pattern=SLUG, max_length=80)
    slug: str = Field(pattern=SLUG, max_length=80)
    version: str = Field(pattern=SEMVER, max_length=40)
    description: str = Field(min_length=1, max_length=320)
    procedure: str = Field(min_length=1, max_length=32768)
    verification: str = Field(min_length=1, max_length=2048)


# This blocks recognizable identifiers before publication. Human review still
# decides whether a procedure is sufficiently general to share.
_PRIVATE = re.compile(
    r"(?i)@|[\x00-\x08\x0b-\x1f\x7f]|(?:sk-|ghp_|gho_|github_pat_|xox[baprs]-)[a-z0-9_-]{8,}|(?:\d{1,3}\.){3}\d{1,3}|https?://|"
    r"(?:/Users/|/home/|sg-mini-\d+)|\b\d{8,}\b|"
    r"\b(?:bearer\s+|(?:api[_-]?key|password|token|secret)\s*[:=])|"
    r"-----BEGIN|[a-z0-9_+/=-]{32,}|(?:密码|密钥|令牌)\s*[:：=]"
)


def propose_skill(market: ResourceMarket, proposal: SkillProposal, source: str) -> dict[str, Any]:
    description = proposal.description
    content = "\n".join((proposal.slug, description, proposal.procedure, proposal.verification))
    if (
        _PRIVATE.search(content)
        or source.strip()
        and source.strip() in content
        or len(description.splitlines()) > 1
    ):
        raise invalid("private_skill_content")
    resource = market.repo.by_slug(proposal.slug)
    resource_id = None
    if resource:
        resource_id = resource["resource_id"]
        detail = market.detail(resource_id)
        if resource["kind"] != "skill" or any(
            v["manifest"].get("target_template") != proposal.template
            for v in [*detail["drafts"], *detail["versions"]]
        ):
            raise invalid("resource_identity")
    manifest = {
        "format": "mosswork.market.v1",
        "kind": "skill",
        "slug": proposal.slug,
        "name": proposal.slug,
        "description": description,
        "version": proposal.version,
        "target_template": proposal.template,
        "changelog": "Reviewed procedure for " + proposal.template,
        "license": "Proprietary",
        "runtime": {"execution_targets": ["server"], "platforms": ["any"]},
    }
    document = (
        f"---\nname: {proposal.slug}\ndescription: {json.dumps(description, ensure_ascii=False)}\n---\n\n"
        f"{proposal.procedure}\n\n## Verification\n\n{proposal.verification}\n"
    )
    draft = market.import_package(
        package_archive(
            {"market.json": json.dumps(manifest).encode(), "SKILL.md": document.encode()}
        ),
        resource_id,
    )
    return market.submit(draft["draft_id"], draft["object_sha256"])
