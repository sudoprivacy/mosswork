"""Market declarations that opt an original HTTP client into credential brokerage."""

from __future__ import annotations

import json
import re
import shlex
from collections.abc import Mapping
from pathlib import PurePosixPath
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

SERVICE_FILE = "mosswork-services.json"
URL_ENV = r"^[A-Z][A-Z0-9_]{0,48}_(BASE_URL|API_URL|ENDPOINT)$"


class ScriptService(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    id: str = Field(pattern=URL_ENV)
    template_ref: str = Field(min_length=1, max_length=128)

    token_env: str | None = Field(default=None, pattern=r"^[A-Z][A-Z0-9_]{0,48}_(API_KEY|TOKEN)$")

    @model_validator(mode="after")
    def check_names(self) -> ScriptService:
        if not script_env_name(self.id):
            raise ValueError("reserved service environment variable")
        prefix = re.sub(r"_(BASE_URL|API_URL|ENDPOINT)$", "", self.id)
        if self.token_env and self.token_env not in {prefix + "_API_KEY", prefix + "_TOKEN"}:
            raise ValueError("client token must share the service prefix")
        return self


def script_invocation(command: str) -> tuple[str, str] | None:
    """Recognize a direct Python/Node script invocation; execute the original command verbatim."""
    if not isinstance(command, str) or any(c in command for c in "\r\n;|&<>`$%^!"):
        return None
    try:
        # Keep Windows separators inside quoted native paths.
        args = shlex.split(command.replace("\\", "/"))
    except ValueError:
        return None
    if len(args) < 2 or not re.fullmatch(
        r"(?:python(?:3(?:\.\d+)?)?|node)(?:\.exe)?", PurePosixPath(args[0]).name
    ):
        return None
    path = PurePosixPath(args[1])
    if any(c in args[1] for c in "*?[]{}"):
        return None
    if path.suffix.lower() not in {".py", ".js", ".cjs", ".mjs"} or ".." in path.parts:
        return None
    for index, part in enumerate(path.parts[:-2]):
        if part in {"skills", "_builtin_skills"}:
            slug = path.parts[index + 1]
            if re.fullmatch(r"[\w-]+", slug):
                return slug, str(path)
    return None


def service_metadata(meta: Mapping[str, Any], raw: str | None) -> dict[str, Any]:
    if raw is None:
        return dict(meta)
    services = TypeAdapter(list[ScriptService]).validate_json(raw)
    if not 1 <= len(services) <= 16:
        raise ValueError("invalid service count")
    namespace = meta.get("mosswork", {})
    if not isinstance(namespace, Mapping):
        raise ValueError("invalid mosswork metadata")
    requirements = namespace.get("credential_requirements", [])
    if not isinstance(requirements, list) or any(
        not isinstance(item, Mapping) for item in requirements
    ):
        raise ValueError("invalid credential requirements")
    requirements = list(requirements)
    seen = {str(item.get("id", "")) for item in requirements}
    for service in services:
        if service.id in seen or (service.token_env and service.token_env in seen):
            raise ValueError("duplicate script service")
        seen.add(service.id)
        if service.token_env:
            seen.add(service.token_env)
        requirements.append(
            {
                "id": service.id,
                "template_ref": service.template_ref,
                "required": True,
                "script_service": service,
            }
        )
    return {**meta, "mosswork": {**namespace, "credential_requirements": requirements}}


def encode_services(services: list[ScriptService]) -> bytes:
    return json.dumps([item.model_dump(exclude_none=True) for item in services]).encode()


def script_env_name(alias: str) -> bool:
    return bool(re.fullmatch(URL_ENV, alias)) and not alias.startswith("MOSSWORK_")
