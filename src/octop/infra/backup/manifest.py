"""Backup archive manifest."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from typing import Any

MANIFEST_VERSION = 1


@dataclass
class AgentBackupEntry:
    agent_id: str
    name: str
    workspace_included: bool = True


@dataclass
class BackupManifest:
    manifest_version: int
    mosswork_version: str
    schema_version: int
    created_at: str
    home: str
    db_file: str = "db/mosswork.db"
    database_driver: str = "sqlite"
    database_dump_format: str = "sqlite_file"
    agents: list[AgentBackupEntry] = field(default_factory=list)
    includes_config: bool = True
    includes_env: bool = False
    includes_skill_packages: bool = True
    includes_plugins: bool = False
    includes_knowledge: bool = False
    includes_chats: bool = True
    includes_company_runtime_skills: bool = False
    includes_resource_market: bool = False
    external_components: list[str] = field(default_factory=list)
    includes_published_experts: bool = False
    source_object_backend: str = ""
    includes_checksums: bool = False

    def to_json(self) -> str:
        payload: dict[str, Any] = {
            "manifest_version": self.manifest_version,
            "mosswork_version": self.mosswork_version,
            "schema_version": self.schema_version,
            "created_at": self.created_at,
            "home": self.home,
            "db_file": self.db_file,
            "database_driver": self.database_driver,
            "database_dump_format": self.database_dump_format,
            "includes_config": self.includes_config,
            "includes_env": self.includes_env,
            "includes_skill_packages": self.includes_skill_packages,
            "includes_plugins": self.includes_plugins,
            "includes_knowledge": self.includes_knowledge,
            "includes_chats": self.includes_chats,
            "includes_company_runtime_skills": self.includes_company_runtime_skills,
            "includes_resource_market": self.includes_resource_market,
            "scope": "application",
            "includes_published_experts": self.includes_published_experts,
            "source_object_backend": self.source_object_backend,
            "includes_checksums": self.includes_checksums,
            "external_components": self.external_components,
            "agents": [asdict(a) for a in self.agents],
        }
        return json.dumps(payload, indent=2, ensure_ascii=False)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BackupManifest:
        agents_raw = data.get("agents") or []
        agents = [
            AgentBackupEntry(
                agent_id=str(row.get("agent_id", "")),
                name=str(row.get("name", "")),
                workspace_included=bool(row.get("workspace_included", True)),
            )
            for row in agents_raw
            if isinstance(row, dict)
        ]
        return cls(
            manifest_version=int(data.get("manifest_version", 0)),
            mosswork_version=str(data.get("mosswork_version", "")),
            schema_version=int(data.get("schema_version", 0)),
            created_at=str(data.get("created_at", "")),
            home=str(data.get("home", "")),
            db_file=str(data.get("db_file", "db/mosswork.db")),
            database_driver=str(data.get("database_driver", "sqlite")),
            database_dump_format=str(data.get("database_dump_format", "sqlite_file")),
            agents=agents,
            includes_company_runtime_skills=bool(
                data.get("includes_company_runtime_skills", False)
            ),
            includes_resource_market=bool(data.get("includes_resource_market", False)),
            includes_published_experts=bool(data.get("includes_published_experts", False)),
            source_object_backend=str(data.get("source_object_backend", "")),
            includes_checksums=bool(data.get("includes_checksums", False)),
            external_components=[str(item) for item in data.get("external_components", [])],
            includes_config=bool(data.get("includes_config", True)),
            includes_env=bool(data.get("includes_env", False)),
            includes_skill_packages=bool(data.get("includes_skill_packages", True)),
            # Older archives never packed ~/.mosswork/plugins; missing key means omit on restore.
            includes_plugins=(
                bool(data["includes_plugins"]) if "includes_plugins" in data else False
            ),
            # Older archives never packed ~/.mosswork/knowledge.
            includes_knowledge=(
                bool(data["includes_knowledge"]) if "includes_knowledge" in data else False
            ),
            # Legacy archives dumped the full database; missing key means chats are present.
            includes_chats=bool(data["includes_chats"]) if "includes_chats" in data else True,
        )

    @classmethod
    def load_text(cls, text: str) -> BackupManifest:
        data = json.loads(text)
        if not isinstance(data, dict):
            msg = "manifest must be a JSON object"
            raise ValueError(msg)
        return cls.from_dict(data)
