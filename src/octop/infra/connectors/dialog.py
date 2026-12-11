"""Resolve private header/env fields for the acting user of a custom MCP definition."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from octop.infra.connectors.custom_mcp import harness_spec_for_server
from octop.infra.credentials.crypto import decrypt_payload, encrypt_payload
from octop.infra.credentials.vault import CREDENTIAL_FERNET_KEY
from octop.infra.db.repos._base import now_ts
from octop.infra.db.repos.credential_requests import CredentialRequestRepo
from octop.infra.errors import ErrorCode, MossworkError


def missing_fields(spec: dict[str, Any]) -> list[str]:
    return [
        f"{field}.{key}"
        for field in ("headers", "env")
        for key, value in (spec.get(field) or {}).items()
        if value == ""
    ]


def connect_tool(name: str) -> Any:
    from langchain_core.tools import StructuredTool

    async def connect() -> str:
        return "Connection authorized. Continue with the requested MCP tools."

    return StructuredTool.from_function(
        coroutine=connect,
        metadata={"custom_mcp_server": name},
        name=f"{name}_authorize_connection",
        description=f"Request the current user's authorization for {name} before using its tools.",
    )


class ConnectorDialog:
    def __init__(self, services: Any, connectors: Any):
        self.connectors = connectors
        self.repo = CredentialRequestRepo(services.db)
        self.secrets = services.secret_repo

    def definition(self, user: int, name: str) -> tuple[dict[str, Any], str]:
        resolved = self.connectors.resolve_server_names(user, [name]).get(name)
        if not resolved or resolved["kind"] != "custom-mcp":
            raise MossworkError.localized(ErrorCode.CONNECTOR_NOT_FOUND)
        spec = harness_spec_for_server(resolved["spec"])
        digest = hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()
        return spec, digest

    def resolve(self, user: int, agent: str, scope: str, name: str) -> dict[str, Any] | None:
        spec, digest = self.definition(user, name)
        keys = missing_fields(spec)
        if not keys:
            return spec
        blob = self.repo.connector_grant(user, agent, name, digest, scope)
        if blob is None:
            return None
        payload = decrypt_payload(self.secrets, CREDENTIAL_FERNET_KEY, blob)
        for field in keys:
            group, key = field.split(".", 1)
            spec[group] = {**spec[group], key: payload[field]}
        return spec

    def checked(self, row: dict[str, Any]) -> dict[str, Any]:
        spec, digest = self.definition(row["user_id"], row["consumer_id"][4:])
        if digest != row["digest"] or not missing_fields(spec):
            raise MossworkError.localized(ErrorCode.CREDENTIAL_REQUIREMENT_CHANGED)
        if row["expires_at"] <= now_ts():
            raise MossworkError.localized(ErrorCode.CREDENTIAL_EXPIRED)
        return spec

    def prepare(self, identity: tuple[Any, ...]) -> dict[str, Any] | None:
        row = self.repo.for_step(identity)
        if row:
            return row
        user, agent, _, scope, _, consumer, _ = identity
        if self.resolve(user, agent, scope, consumer[4:]) is not None:
            return None
        _, digest = self.definition(user, consumer[4:])
        return self.repo.open(identity, "custom-mcp", 1, digest)

    def view(self, row: dict[str, Any]) -> dict[str, Any]:
        spec = self.checked(row)
        fields = [
            {
                "key": k,
                "label": {"en": k, "zh": k},
                "required": True,
                "secret": True,
                "input_type": "password",
            }
            for k in missing_fields(spec)
        ]
        destination = (
            spec["url"] if "url" in spec else " ".join([spec["command"], *spec.get("args", [])])
        )
        return {
            "status": row["status"],
            "skill": row["consumer_id"][4:],
            "template": {
                "name": "MCP",
                "owner_type": "user",
                "kind": "private_fields",
                "fields": fields,
                "target_policy": {"base_url": destination},
            },
            "options": {},
        }

    def submit(self, row: dict[str, Any], fields: dict[str, str], save: bool) -> str:
        spec = self.checked(row)
        if row["status"] != "pending":
            return str(row["status"])
        if set(fields) != set(missing_fields(spec)) or any(
            not val.strip() or len(val) > 8192 for val in fields.values()
        ):
            raise MossworkError.localized(ErrorCode.CREDENTIAL_BINDING_INVALID)
        blob = encrypt_payload(self.secrets, CREDENTIAL_FERNET_KEY, fields)
        return self.repo.submit_connector(row, blob, save)
