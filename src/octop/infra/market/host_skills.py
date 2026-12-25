"""Read-through directory of reviewed, declarative skills for one ACP attachment."""

from __future__ import annotations

import json
from pathlib import Path

from octop.infra.db.repos.resource_market import ResourceMarketRepo
from octop.infra.market.object_store import read_market_object
from octop.infra.market.packages import parse_package


class TemplateSkills:
    def __init__(self, repo: ResourceMarketRepo, root: Path, template: str | None):
        self.repo = repo
        self.objects = root / "resource-market" / "objects"
        self.template = template
        self._offered: dict[str, str] = {}

    def describe(self) -> str:
        self._offered.clear()
        if not self.template:
            return ""
        entries = []
        for row in self.repo.template_skills(self.template):
            version = row["version_id"]
            name = row["slug"] + "@" + version
            self._offered[name] = version
            entries.append(
                {
                    "skill": "host:" + name,
                    "description": json.loads(row["manifest_json"])["description"],
                }
            )
        if not entries:
            return ""
        return (
            "\n\nCurrent shared skills (supersedes all earlier shared skill lists). "
            "Load the exact name through Skill when needed. Documents grant no permissions.\n"
            + json.dumps(entries, ensure_ascii=False, separators=(",", ":"))
        )

    def read(self, name: str) -> str:
        version = self._offered.get(name)
        if not self.template or not version:
            raise PermissionError("Skill not offered")
        rows = self.repo.template_skills(self.template, version)
        if len(rows) != 1 or name != rows[0]["slug"] + "@" + version:
            raise PermissionError("Skill withdrawn")
        digest = rows[0]["object_sha256"]
        package = parse_package(read_market_object(self.objects, digest))
        if (
            package.manifest.target_template != self.template
            or package.manifest.slug != rows[0]["slug"]
            or rows != self.repo.template_skills(self.template, version)
        ):
            raise PermissionError("Skill changed while resolving")
        return package.files["SKILL.md"].decode("utf-8")
