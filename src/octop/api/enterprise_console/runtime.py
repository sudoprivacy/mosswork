"""Private worker endpoints for the moss-enterprise control plane."""

import asyncio
import base64
import json
import mimetypes
import os
import secrets
import time
from collections.abc import AsyncIterator
from typing import Any, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from langchain_core.messages import convert_to_messages
from pydantic import BaseModel, Field, SecretStr

from octop.api.deps import get_server
from octop.api.enterprise_console.oauth import router as oauth_router
from octop.api.routers.connectors import (
    CreateInstanceBody,
    PatchInstanceBody,
    create_instance,
    patch_instance,
)
from octop.api.routers.skill_market import (
    InstallSkillRelease,
    SkillInstallationResult,
    SkillInstallPreview,
    SkillTarget,
)
from octop.api.routers.skill_market import install as install_market_release
from octop.api.routers.skill_market import preview as preview_market_release
from octop.api.routers.skill_packages import CreatePackageSkillBody, create_package_skill
from octop.infra.company_runtime.connector_broker import ConnectorBroker
from octop.infra.company_runtime.connector_side_effects import side_effect_for
from octop.infra.connectors.catalog import (
    ConnectorCatalogEntry,
    catalog_entry_to_dict,
    list_catalog,
)
from octop.infra.connectors.service import ConnectorService
from octop.infra.market.expert_installation import LocalExpertMarket
from octop.infra.market.skill_installation import LocalSkillMarket
from octop.infra.skills.enterprise_catalog import (
    catalog_choices,
    market_page,
)
from octop.infra.users.model_access import ModelAccess
from octop.infra.users.permissions import user_has_permission
from octop.infra.users.resource_policy import assert_token_quota_available
from octop.infra.utils.asyncio import offload
from octop.infra.utils.llm_text import llm_text_content


def authenticate(authorization: str = Header(default="")) -> None:
    key = os.environ.get("MOSSWORK_ENTERPRISE_RUNTIME_SECRET", "")
    if len(key) < 32 or not secrets.compare_digest(
        authorization.encode(), ("Bearer " + key).encode()
    ):
        raise HTTPException(403)


router = APIRouter(
    prefix="/internal/enterprise",
    dependencies=[Depends(authenticate)],
    include_in_schema=False,
)


class Principal(BaseModel):
    user_id: int = Field(gt=0)


class Inference(Principal):
    agent_id: str
    run_id: UUID
    manifest: dict[str, Any]
    question: str = Field(max_length=16000)
    history: list[dict[str, str]] = Field(default_factory=list, max_length=6)
    tool_result: str | None = Field(default=None, max_length=30000)


class ToolCall(Principal):
    instance_id: str | None = None
    credential_owner: int | None = None
    connector_kind: str | None = None
    approved: bool = False
    run_id: UUID
    connector: str
    tool: str
    arguments: dict[str, Any]


async def actor(server: Any, uid: int) -> dict[str, Any]:
    row = await offload(server.services.user_repo.get, uid)
    if not row or row.disabled:
        raise HTTPException(403)
    org = server.communication
    dept = ""
    if org and org.enabled and row.role != "admin":
        membership = await org.resource_membership(uid)
        if not membership.get("enabled"):
            raise HTTPException(403)
        dept = str(membership.get("department_id") or "")
    managers = os.getenv("MOSSWORK_ENTERPRISE_MANAGERS", "").split(",")
    return {
        "id": uid,
        "name": row.display_name or row.username,
        "department": dept,
        "admin": row.role == "admin",
        "manager": bool(dept and str(uid) in managers),
    }


class IdentityCheck(Principal):
    session_ref: str | None = None


@router.post("/identity")
async def identity(body: IdentityCheck, server: Any = Depends(get_server)) -> dict[str, Any]:
    if body.session_ref and await offload(
        server.services.communication_identity_repo.session_revoked, body.session_ref
    ):
        raise HTTPException(403)
    return await actor(server, body.user_id)


class IdentityBatch(BaseModel):
    user_ids: list[int] = Field(min_length=1, max_length=100)


@router.post("/identities")
async def identities(body: IdentityBatch, server: Any = Depends(get_server)) -> dict[str, Any]:
    async def one(uid: int) -> dict[str, Any] | None:
        row = await offload(server.services.user_repo.get, uid)
        if not row or row.disabled:
            return None
        return {"id": row.id, "name": row.display_name or row.username}

    items = [item for item in await asyncio.gather(*map(one, body.user_ids)) if item]
    return {"items": items}


class UserSearch(BaseModel):
    query: str = Field(min_length=1, max_length=100)


@router.post("/user-search")
async def user_search(body: UserSearch, server: Any = Depends(get_server)) -> dict[str, Any]:
    rows = await offload(server.services.user_repo.search_by_exact_name, body.query)
    return {"items": [{"id": r.id, "name": r.display_name or r.username} for r in rows]}


class Binding(BaseModel):
    issuer: str = Field(max_length=2048)
    subject: str = Field(min_length=1, max_length=512)


@router.post("/resolve")
async def resolve(body: Binding, server: Any = Depends(get_server)) -> dict[str, Any]:
    provider = await offload(server.services.sso_repo.get_by_kind, "oidc")
    if (
        not provider
        or not provider.enabled
        or provider.issuer.rstrip("/") != body.issuer.rstrip("/")
    ):
        raise HTTPException(403)
    row = await offload(server.services.user_repo.get_by_sso, provider.id, body.subject)
    if not row or row.disabled:
        raise HTTPException(403)
    return {"id": row.id}


class NativeAgent(Principal):
    source_id: str = Field(min_length=1, max_length=255)


async def require_agent_manager(server: Any, uid: int) -> None:
    viewer = await actor(server, uid)
    if not (viewer["admin"] or viewer["manager"]):
        raise HTTPException(403)


@router.post("/native-agents")
async def native_agents(body: Principal, server: Any = Depends(get_server)) -> dict[str, Any]:
    await require_agent_manager(server, body.user_id)
    rows = await offload(
        server.services.agent_repo.list_by_user, body.user_id, include_disabled=False
    )
    return {
        "items": [
            {"id": row.agent_id, "name": row.name, "model": row.default_model} for row in rows
        ]
    }


@router.post("/native-agent")
async def native_agent(body: NativeAgent, server: Any = Depends(get_server)) -> dict[str, Any]:
    await require_agent_manager(server, body.user_id)
    row = await offload(server.services.agent_repo.get, body.source_id)
    if not row or row.user_id != body.user_id or not row.enabled:
        raise HTTPException(404)
    return {
        "name": row.name,
        "description": row.description or "",
        "prompt": row.system_prompt or "",
        "model": row.default_model or "",
    }


@router.post("/expert-templates")
async def expert_templates(body: Principal, server: Any = Depends(get_server)) -> dict[str, Any]:
    await require_agent_manager(server, body.user_id)
    catalog = server.expert_catalog
    templates = catalog.list_summaries() if catalog else []
    return {
        "items": [
            {"id": row.id, "name": row.label_zh} for row in templates if catalog.is_bundled(row.id)
        ]
    }


@router.post("/expert-template")
async def expert_template(body: NativeAgent, server: Any = Depends(get_server)) -> dict[str, str]:
    await require_agent_manager(server, body.user_id)
    catalog = server.expert_catalog
    expert = catalog.get(body.source_id) if catalog else None
    if not expert or not catalog.is_bundled(body.source_id):
        raise HTTPException(404)
    paths = [p for p in expert.prompt_files if p in expert.files]
    files = await offload(catalog.read_file_contents, body.source_id, paths=paths)
    return {"prompt": "\n\n".join(f["content"] for f in files)}


def key_connector_types() -> dict[str, ConnectorCatalogEntry]:
    return {
        e.kind: e for e in list_catalog() if e.phase == "available" and e.manual_credential_fields
    }


def enterprise_instances(server: Any, uid: int) -> dict[str, Any]:
    repo = server.services.repos.connector_repo
    return {
        r.mcp_server_name: r
        for r in repo.list_by_user(uid)
        if repo.parse_config_json(r).get("enterprise_managed")
    }


@router.post("/credentials", summary="List Enterprise connector credential status")
async def credentials(body: Principal, server: Any = Depends(get_server)) -> dict[str, Any]:
    await require_agent_manager(server, body.user_id)
    rows = await offload(enterprise_instances, server, body.user_id)
    return {
        "items": [
            {
                "instance_id": r.instance_id,
                "display_name": r.display_name,
                "kind": r.kind,
                "mcp_server_name": r.mcp_server_name,
                "status": r.status,
                "has_credentials": r.has_credentials,
            }
            for r in rows.values()
        ],
        "types": [
            catalog_entry_to_dict(entry, locale="zh") for entry in key_connector_types().values()
        ],
    }


class ConnectorKey(Principal):
    kind: str
    instance_id: str = ""
    display_name: str = Field(default="", max_length=100)
    credentials: dict[str, SecretStr] = Field(default_factory=dict, max_length=32)
    # Older Enterprise pages posted a single secret and optional service identifier.
    secret: SecretStr | None = None
    client_id: str = Field(default="", max_length=255)


def manual_credentials(body: ConnectorKey, entry: ConnectorCatalogEntry) -> dict[str, str]:
    fields = entry.manual_credential_fields
    supplied = {k: v.get_secret_value().strip() for k, v in body.credentials.items()}
    if body.secret is not None and not supplied:
        secrets = [f for f in fields if f.secret]
        identifiers = [f for f in fields if not f.secret]
        if len(secrets) != 1:
            raise HTTPException(422)
        supplied[secrets[0].key] = body.secret.get_secret_value().strip()
        if body.client_id and len(identifiers) == 1:
            supplied[identifiers[0].key] = body.client_id.strip()
    allowed = {f.key for f in fields if not body.instance_id or f.secret}
    if supplied.keys() - allowed or any(len(v) > 8192 for v in supplied.values()):
        raise HTTPException(422)
    values = {k: v for k, v in supplied.items() if v}
    if not values or (
        not body.instance_id and any(f.required and f.key not in values for f in fields)
    ):
        raise HTTPException(422)
    return values


@router.post("/connector-key", summary="Create or rotate a private Enterprise connector credential")
async def save_connector_key(
    body: ConnectorKey, server: Any = Depends(get_server)
) -> dict[str, Any]:
    await require_agent_manager(server, body.user_id)
    user = await offload(server.user_manager.get_by_id, body.user_id)
    entry = key_connector_types().get(body.kind)
    if not user or not user_has_permission(user, "connectors") or entry is None:
        raise HTTPException(403)
    creds = manual_credentials(body, entry)
    if body.instance_id:
        owned = await offload(enterprise_instances, server, body.user_id)
        if not any(
            r.instance_id == body.instance_id and r.kind == body.kind for r in owned.values()
        ):
            raise HTTPException(403)
        info = await patch_instance(
            body.instance_id, PatchInstanceBody(credentials=creds), user, server
        )
    else:
        info = await create_instance(
            CreateInstanceBody(
                kind=body.kind,
                display_name=body.display_name.strip() or entry.name,
                credentials=creds,
            ),
            user,
            server,
        )
        repo = server.services.repos.connector_repo
        row = await offload(repo.get, info["instance_id"])
        cfg = repo.parse_config_json(row)
        cfg["enterprise_managed"] = True
        await offload(repo.update_config_json, row.instance_id, json.dumps(cfg, ensure_ascii=False))
    return {"instance_id": info["instance_id"], "has_credentials": info["has_credentials"]}


class ResourceSelection(Principal):
    kind: Literal["skill", "expert"] = "skill"
    category: Literal[
        "all", "picker", "skill", "expert", "connector", "market", "resolve", "workspace"
    ] = "all"
    offset: int = Field(default=0, ge=0)
    query: str = Field(default="", max_length=200)
    include_tool_schemas: bool = False
    refs: list[str] = Field(default_factory=list)


@router.post(
    "/resource-choices",
    summary="List bindable mosswork skills, expert definitions and connector instances",
)
async def resource_choices(
    body: ResourceSelection, server: Any = Depends(get_server)
) -> dict[str, Any]:
    await require_agent_manager(server, body.user_id)
    user = await offload(server.user_manager.get_by_id, body.user_id)
    if user is None:
        raise HTTPException(403)
    if body.category == "market":
        return await offload(market_page, server, user, body.kind, body.offset, body.query)
    items, unavailable_experts, need_connectors = await catalog_choices(
        server, user, set(body.refs), body.category, body.include_tool_schemas
    )
    if not need_connectors:
        return {"items": items, "unavailable_experts": unavailable_experts}
    connector = broker(server, body.user_id)
    instances = await offload(connector.service.list_instances_for_api, body.user_id)
    instances_by_name = {i["mcp_server_name"]: i for i in instances}
    names = await offload(connector.service.list_active_mcp_server_names, body.user_id)
    delegated = await offload(enterprise_instances, server, body.user_id)
    unavailable = []
    for name in dict.fromkeys(names):
        rows = await connector.list_task_tools(task(uuid4(), [name]), [name])
        available = [row for row in rows if row["available"] and row["tool_name"]]
        if not available:
            unavailable.append(name)
            continue
        member_refs = []
        for row in available:
            tool_name = row["tool_name"]
            ref = json.dumps(
                [name, row["kind"], tool_name], ensure_ascii=False, separators=(",", ":")
            )
            member_refs.append("tool/" + ref)
            items.append(
                {
                    "ref": "tool/" + ref,
                    "name": tool_name,
                    "group": name,
                    "kind": "tool",
                    "connector": name,
                    "tool": tool_name,
                    "connector_kind": row["kind"],
                    **(
                        {"description": row["description"], "input_schema": row["input_schema"]}
                        if body.include_tool_schemas
                        else {}
                    ),
                    **(
                        {
                            "credential_owner": body.user_id,
                            "instance_id": delegated[name].instance_id,
                        }
                        if name in delegated
                        else {}
                    ),
                }
            )
        items.append(
            {
                "ref": "connector/" + name,
                "kind": "connector",
                "group": "已配置连接器",
                "name": instances_by_name.get(name, {}).get("display_name") or name,
                "connector_kind": instances_by_name.get(name, {}).get("kind", ""),
                "description": (instances_by_name.get(name, {}).get("description") or "")[:240],
                "members": member_refs,
            }
        )
    return {"items": items, "unavailable": unavailable, "unavailable_experts": unavailable_experts}


class MarketIcon(Principal):
    kind: Literal["skill", "expert"]
    version_id: str = Field(max_length=255)


@router.post("/market-icon", summary="Read a published resource icon")
async def market_icon(body: MarketIcon, server: Any = Depends(get_server)) -> dict[str, str]:
    await require_agent_manager(server, body.user_id)
    user = await offload(server.user_manager.get_by_id, body.user_id)
    if not user or not user_has_permission(
        user, "experts" if body.kind == "expert" else "skill_packages"
    ):
        raise HTTPException(403)
    path, content = await offload(
        LocalExpertMarket(server.services).icon, body.version_id, kind=body.kind
    )
    mime = mimetypes.guess_type(path)[0]
    if mime not in {"image/png", "image/jpeg", "image/webp", "image/gif", "image/svg+xml"}:
        raise HTTPException(404)
    return {"mime": mime, "content": base64.b64encode(content).decode("ascii")}


class SkillLibraryRequest(Principal):
    offset: int = Field(default=0, ge=0)


async def library_user(server: Any, uid: int) -> Any:
    await require_agent_manager(server, uid)
    user = await offload(server.user_manager.get_by_id, uid)
    if not user or not user_has_permission(user, "skill_packages"):
        raise HTTPException(403)
    return user


@router.post("/skill-library", summary="Browse the shared skill market and writable packages")
async def skill_library(
    body: SkillLibraryRequest, server: Any = Depends(get_server)
) -> dict[str, Any]:
    user = await library_user(server, body.user_id)
    packages = await offload(server.services.skill_package_repo.list_all)
    market = await offload(LocalSkillMarket(server.services).catalog, body.offset, 60)
    return {
        "packages": [
            {"id": p.id, "name": p.name}
            for p in packages
            if user.is_admin or p.created_by == str(user.id)
        ],
        "market": market,
    }


class MarketPreview(Principal, SkillTarget):
    version_id: str = Field(min_length=1, max_length=255)


class MarketInstall(Principal, InstallSkillRelease):
    version_id: str = Field(min_length=1, max_length=255)


@router.post(
    "/preview-skill",
    summary="Preview changes to a shared skill package",
    response_model=SkillInstallPreview,
)
async def preview_skill(body: MarketPreview, server: Any = Depends(get_server)) -> Any:
    user = await library_user(server, body.user_id)
    return await preview_market_release(
        body.version_id, body, user, LocalSkillMarket(server.services)
    )


@router.post(
    "/install-skill",
    summary="Install a market skill in a shared package",
    response_model=SkillInstallationResult,
)
async def install_skill(body: MarketInstall, server: Any = Depends(get_server)) -> Any:
    user = await library_user(server, body.user_id)
    return await install_market_release(
        body.version_id, body, user, LocalSkillMarket(server.services), server
    )


class SharedSkill(Principal):
    package_id: str = Field(min_length=1, max_length=255)
    slug: str = Field(min_length=1, max_length=100, pattern=r"^[\w-]+$")
    content: str = Field(min_length=1, max_length=64000)


@router.post("/create-shared-skill", summary="Create a skill in a writable mosswork package")
async def create_shared_skill(
    body: SharedSkill, request: Request, server: Any = Depends(get_server)
) -> dict[str, Any]:
    user = await library_user(server, body.user_id)
    skill = await create_package_skill(
        body.package_id,
        CreatePackageSkillBody(name=body.slug, content=body.content),
        request,
        server,
        user,
    )
    return {"ref": f"package/{body.package_id}/{skill['slug']}", "name": skill["name"]}


@router.post("/models")
async def models(body: Principal, server: Any = Depends(get_server)) -> dict[str, Any]:
    await actor(server, body.user_id)
    access = ModelAccess(server.services)
    catalog = await offload(access.catalog)
    refs = await offload(access.filter_refs, body.user_id, [m["ref"] for m in catalog])
    policy = await offload(server.services.user_policy_repo.get, body.user_id, "token_quota")
    from octop.infra.agents.providers.store import ProviderStore

    providers = await offload(ProviderStore(server.services.provider_repo).build_harness_configs)
    allowed_names = {ref.split("/", 1)[0] for ref in refs}
    return {
        "models": refs,
        "endpoints": {p.id: p.base_url for p in providers if p.id in allowed_names},
        "quota": policy.value if policy and policy.enabled else None,
    }


def broker(server: Any, uid: int, principal: int | None = None) -> ConnectorBroker:
    services = server.services
    return ConnectorBroker(
        db=services.db,
        service=ConnectorService(
            repo=services.repos.connector_repo,
            secret_repo=services.secret_repo,
            settings_repo=services.settings_repo,
            config=services.config,
        ),
        audit_repo=services.audit_repo,
        owner=uid,
        actor=str(principal or uid),
    )


def task(run_id: UUID, names: list[str]) -> dict[str, str]:
    return {"task_id": str(run_id), "request_json": json.dumps({"mcp_servers": names})}


class Completion(BaseModel):
    model: str
    messages: list[dict[str, Any]]
    tools: list[dict[str, Any]] = Field(default_factory=list)
    stream: bool = False


@router.post("/model/v1/chat/completions")
async def completion(
    body: Completion, x_employee: int = Header(gt=0), server: Any = Depends(get_server)
) -> dict[str, Any]:
    await actor(server, x_employee)
    services = server.services
    await offload(ModelAccess(services).require, x_employee, body.model)
    await offload(
        assert_token_quota_available, services.user_policy_repo, services.usage_repo, x_employee
    )
    factory = server.app_runtime.agent_registry.company_model_factory()
    model = factory.get_chat_model(body.model)
    if body.tools:
        model = model.bind_tools(body.tools)
    reply = await asyncio.wait_for(model.ainvoke(convert_to_messages(body.messages)), 80)
    usage = reply.usage_metadata or {}
    total = int(usage.get("input_tokens", 0)) + int(usage.get("output_tokens", 0))
    await offload(services.usage_repo.charge_enterprise_tokens, x_employee, total)
    message: dict[str, Any] = {"role": "assistant", "content": llm_text_content(reply)}
    if reply.tool_calls:
        message["tool_calls"] = [
            {
                "id": c["id"],
                "type": "function",
                "function": {"name": c["name"], "arguments": json.dumps(c["args"])},
            }
            for c in reply.tool_calls
        ]
    return {
        "id": reply.id or str(uuid4()),
        "object": "chat.completion",
        "created": int(time.time()),
        "model": body.model,
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": "tool_calls" if reply.tool_calls else "stop",
            }
        ],
        "usage": {
            "prompt_tokens": usage.get("input_tokens", 0),
            "completion_tokens": usage.get("output_tokens", 0),
            "total_tokens": total,
        },
    }


async def verify_enterprise_instance(server: Any, owner: int, name: str, instance_id: str) -> None:
    await require_agent_manager(server, owner)
    rows = await offload(enterprise_instances, server, owner)
    row = rows.get(name)
    if not row or row.instance_id != instance_id or row.status != "active":
        raise HTTPException(403)


async def descriptors(
    server: Any, body: Inference
) -> AsyncIterator[tuple[dict[str, Any], dict[str, Any]]]:
    await actor(server, body.user_id)
    for cap in body.manifest["capabilities"]:
        if cap["kind"] != "tool":
            continue
        owner = body.user_id
        if cap.get("instance_id"):
            owner = cap.get("credential_owner")
            if not owner:
                raise HTTPException(403)
            await verify_enterprise_instance(server, owner, cap["connector"], cap["instance_id"])
        connector = broker(server, owner, body.user_id)
        rows = await connector.list_task_tools(
            task(body.run_id, [cap["connector"]]), [cap["connector"]]
        )
        desc = next(
            (
                d
                for d in rows
                if d["tool_name"] == cap["tool"]
                and d["available"]
                and (not cap.get("connector_kind") or d["kind"] == cap["connector_kind"])
            ),
            None,
        )
        if desc is None:
            raise HTTPException(403)
        yield cap, desc


@router.post("/schemas")
async def schemas(body: Inference, server: Any = Depends(get_server)) -> dict[str, Any]:
    return {
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": f"cap_{cap['id']}",
                    "description": desc["description"],
                    "parameters": desc["input_schema"],
                },
            }
            async for cap, desc in descriptors(server, body)
        ]
    }


class Proposal(Inference):
    call: dict[str, Any]


@router.post("/proposal")
async def proposal(body: Proposal, server: Any = Depends(get_server)) -> dict[str, Any]:
    async for cap, desc in descriptors(server, body):
        if body.call["name"] == f"cap_{cap['id']}":
            effect = side_effect_for(
                desc["kind"], cap["tool"], desc, {**body.call["args"], **cap["fixed_arguments"]}
            )
            return {
                "call": {"capability_id": cap["id"], "arguments": body.call["args"]},
                "decision": "allow" if effect.level == "read_only" else "approval",
            }
    raise HTTPException(403)


@router.post("/tool")
async def tool(body: ToolCall, server: Any = Depends(get_server)) -> dict[str, Any]:
    await actor(server, body.user_id)
    owner = body.user_id
    if body.instance_id:
        if not body.credential_owner:
            raise HTTPException(403)
        owner = body.credential_owner
        await verify_enterprise_instance(server, owner, body.connector, body.instance_id)
    connector = broker(server, owner, body.user_id)
    current_task = task(body.run_id, [body.connector])
    descriptors = await connector.list_task_tools(current_task, [body.connector])
    desc = next(
        (
            d
            for d in descriptors
            if d["available"]
            and d["tool_name"] == body.tool
            and (not body.connector_kind or d["kind"] == body.connector_kind)
        ),
        None,
    )
    if desc is None or (
        not body.approved
        and side_effect_for(desc["kind"], body.tool, desc, body.arguments).level != "read_only"
    ):
        raise HTTPException(403)
    return await connector.call_tool(
        task(body.run_id, [body.connector]),
        server_name=body.connector,
        tool_name=body.tool,
        arguments=body.arguments,
        tool_call_id="1",
        idempotency_key=f"{body.run_id}:1",
        confirmed=body.approved,
    )


# OAuth routes use the employee's login or client credentials; the private
# runtime routes keep their separate machine credential.
endpoints = APIRouter()
endpoints.include_router(router)
endpoints.include_router(oauth_router)
