"""Desktop task service grants are constrained by the immutable skill snapshot and live binding."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from octop.infra.company_runtime.service import CompanyRuntimeService, denied
from octop.infra.company_runtime.skills import read_asset
from octop.infra.credentials.broker import ScriptGrant, ServiceReply
from octop.infra.credentials.script_services import SERVICE_FILE, ScriptService
from octop.infra.utils.asyncio import offload


class SkillRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    binding_id: str = Field(min_length=1, max_length=128)
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"]
    path: str = Field(min_length=1, max_length=4096)
    query: dict[str, str] | None = None
    body: dict[str, Any] | None = None
    public: bool = False
    transfer: dict[str, Any] | None = None
    idempotency_key: str | None = None


async def task_grants(
    svc: CompanyRuntimeService, task_id: str, slug: str
) -> tuple[str, list[ScriptGrant]]:
    task = await svc.task(task_id, active=True)
    assets = {item["path"]: item for item in json.loads(task["expert_json"])["skills"]}
    root = f"skills/{slug}/"
    if root + "SKILL.md" not in assets or root + SERVICE_FILE not in assets:
        raise denied("skill_not_granted", 403)
    data = await offload(
        read_asset,
        svc.services.paths.root / "company-runtime-skills",
        assets[root + SERVICE_FILE]["sha256"],
    )
    declared = TypeAdapter(list[ScriptService]).validate_json(data)
    broker = svc.server.credential_broker
    grants = await broker.script_grants(task["agent_id"], svc.owner, slug)
    matching = [grant for grant in grants if grant.service in declared]
    if not declared or len(matching) != len(declared):
        raise denied("skill_service_not_bound", 403)
    return task["agent_id"], matching


async def call_task_service(
    svc: CompanyRuntimeService, task_id: str, slug: str, body: SkillRequest
) -> ServiceReply:
    agent, grants = await task_grants(svc, task_id, slug)
    grant = next((g for g in grants if g.binding_id == body.binding_id), None)
    if grant is None:
        raise denied("skill_service_not_bound", 403)
    reply: ServiceReply = await svc.server.credential_broker.script_call(
        agent,
        svc.owner,
        slug,
        grant,
        method=body.method,
        path=body.path,
        query=body.query,
        body=body.body,
        transfer=body.transfer,
        public=body.public,
        idempotency_key=body.idempotency_key,
        task_id=task_id,
    )
    return reply


def desktop_skill_services(
    client: Any, task_id: str, cache: Path, skills: list[dict[str, Any]]
) -> Any:
    from octop.infra.agents.middleware.skill_services import SkillServicesMiddleware
    from octop.infra.credentials.script_transport import CallService

    hashes = {item["path"]: item["sha256"] for item in skills}

    async def prepare(slug: str, script: str) -> tuple[list[ScriptGrant], CallService] | None:
        directory = cache / "skills" / slug
        path = Path(script)
        if (
            f"skills/{slug}/{SERVICE_FILE}" not in hashes
            or not path.is_absolute()
            or not path.is_relative_to(directory)
            or path.relative_to(cache).as_posix() not in hashes
        ):
            return None
        relative = path.relative_to(cache)

        def verify_script() -> None:
            if (
                path.resolve() != cache.resolve() / relative
                or hashlib.sha256(path.read_bytes()).hexdigest() != hashes[relative.as_posix()]
            ):
                raise ValueError("skill_checksum_mismatch")

        await offload(verify_script)
        endpoint = f"tasks/{task_id}/skill-services/{slug}"
        grants = TypeAdapter(list[ScriptGrant]).validate_python(await client.request(endpoint))
        by_alias = {grant.service.id: grant.binding_id for grant in grants}

        async def call(request: dict[str, Any]) -> dict[str, Any]:
            from octop.infra.company_runtime.client import CompanyServiceError

            payload = {k: v for k, v in request.items() if k != "alias"}
            try:
                result = await client.request(
                    endpoint, {**payload, "binding_id": by_alias[request["alias"]]}
                )
            except CompanyServiceError as exc:
                return ServiceReply(status=exc.status, text=str(exc)).model_dump()
            return ServiceReply.model_validate(result).model_dump()

        return grants, call

    return SkillServicesMiddleware(prepare, [str(cache / "skills")])
