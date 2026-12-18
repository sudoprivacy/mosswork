"""Credential vault API routers (user + admin).

``user_router`` mounts under ``/api`` (permission ``credentials``); the admin
router mounts under ``/api/admin`` (permission ``credential_templates``).
Secrets never appear in request or response bodies beyond the create/rotate
input, which goes straight into the vault.
"""

from __future__ import annotations

import logging
from typing import Any, Literal, cast

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field

from octop.api.common.agent import require_agent_owner_row, require_agent_row
from octop.api.deps import current_user, get_server, require_permission
from octop.infra.credentials.models import (
    CredentialCreateBody,
    CredentialKind,
    OwnerType,
    TargetPolicy,
    TemplateCreateBody,
    TemplateField,
    TemplatePatchBody,
)
from octop.infra.credentials.requirements import (
    refresh_effective_bindings,
    skill_requirement_info,
)
from octop.infra.credentials.service import CredentialService
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.utils.asyncio import offload
from octop.infra.utils.locale import resolve_request_locale

logger = logging.getLogger(__name__)

user_router = APIRouter()
admin_router = APIRouter()


class BindingCreateBody(BaseModel):
    credential_id: str
    consumer_type: Literal["agent_skill", "cron_job"]
    consumer_id: str
    agent_id: str | None = None
    binding_alias: str
    requirement_id: str | None = None


class RotateBody(BaseModel):
    field_values: dict[str, str] = Field(default_factory=dict)


_SKILL_ROOTS = ("skills", "_builtin_skills")


def _svc(server: Any) -> CredentialService:
    return cast(CredentialService, server.credential_service)


async def _read_skill_metadata(server: Any, agent_id: str, slug: str) -> Any:
    from octop.infra.skills.documents import agent_skill_document

    doc = await agent_skill_document(server, agent_id, slug)
    return doc.get("service_metadata", doc["frontmatter"]) if doc else None


def _skill_requirement_info(
    server: Any, meta: Any, requirement_id: str | None
) -> tuple[str | None, str]:
    template_ref, digest, _requirements = skill_requirement_info(
        meta, server.services.credential_template_repo, requirement_id
    )
    return template_ref, digest


# --------------------------------------------------------------------- user


@user_router.get("/credential-templates", summary="List usable credential templates")
async def list_templates(
    request: Request,
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
    _: Any = Depends(require_permission("credentials")),
) -> list[dict[str, Any]]:
    include_all = user.is_admin or "credential_templates" in (user.permissions or [])
    return _svc(server).list_templates(resolve_request_locale(request), include_all=include_all)


@user_router.get("/credentials", summary="List visible credentials")
async def list_credentials(
    request: Request,
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
    _: Any = Depends(require_permission("credentials")),
) -> list[dict[str, Any]]:
    return await _svc(server).list_credentials(user.id, resolve_request_locale(request))


@user_router.post("/credentials", status_code=201, summary="Create own credential")
async def create_credential(
    body: CredentialCreateBody,
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
    _: Any = Depends(require_permission("credentials")),
) -> dict[str, Any]:
    return await _svc(server).create_user_credential(user.id, user.username, body)


@user_router.get(
    "/credentials/oauth2/callback",
    summary="OAuth2 authorization callback (register before /{credential_id})",
)
async def oauth2_callback(
    request: Request,
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
    _: Any = Depends(require_permission("credentials")),
    code: str = Query(default=""),
    state: str = Query(default=""),
) -> RedirectResponse:
    broker = server.credential_broker
    resolved = broker.consume_oauth2_state(state) if state else None
    if resolved is None:
        raise MossworkError(ErrorCode.CREDENTIAL_BROKER_DENIED, "invalid or expired state")
    credential_db_id, bound_user_id, version = resolved
    if user.id != bound_user_id:
        raise MossworkError(ErrorCode.CREDENTIAL_SCOPE_DENIED, "state user mismatch")
    credential = server.services.credential_repo.get_by_db_id(credential_db_id)
    if credential is None:
        raise MossworkError(ErrorCode.CREDENTIAL_NOT_FOUND, "credential missing")
    if credential.current_version != version or credential.status != "active":
        raise MossworkError.localized(ErrorCode.CREDENTIAL_BINDING_INVALID)
    await broker.complete_authorization(credential, code=code)
    return RedirectResponse(url="/credentials", status_code=303)


@user_router.get("/credentials/{credential_id}", summary="Credential detail")
async def get_credential(
    request: Request,
    credential_id: str,
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
    _: Any = Depends(require_permission("credentials")),
) -> dict[str, Any]:
    return await _svc(server).get_credential(
        user.id, resolve_request_locale(request), credential_id
    )


@user_router.post("/credentials/{credential_id}/test", summary="Test a credential")
async def test_credential(
    credential_id: str,
    body: RotateBody | None = None,
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
    _: Any = Depends(require_permission("credentials")),
) -> dict[str, Any]:
    svc = _svc(server)
    department_id = await svc.department_id_of(user.id)
    credential = svc.get_credential_row(user.id, credential_id, department_id)
    status, text = await server.credential_broker.execute_test(
        credential=credential,
        username=user.username,
        field_values=body.field_values if body else None,
    )
    return {"status": status, "result": text[:4000]}


@user_router.post(
    "/credentials/{credential_id}/oauth2/authorize",
    summary="Start OAuth2 authorization",
)
async def oauth2_authorize(
    credential_id: str,
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
    _: Any = Depends(require_permission("credentials")),
) -> dict[str, str]:
    svc = _svc(server)
    department_id = await svc.department_id_of(user.id)
    credential = svc.get_credential_row(user.id, credential_id, department_id)
    url = await server.credential_broker.build_authorization_url(credential, user.id, user.username)
    return {"authorize_url": url}


@user_router.post("/credentials/{credential_id}/rotate", summary="Rotate credential")
async def rotate_credential(
    body: RotateBody,
    credential_id: str,
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
    _: Any = Depends(require_permission("credentials")),
) -> dict[str, Any]:
    svc = _svc(server)
    return svc.rotate_credential(
        user.id,
        user.username,
        credential_id,
        body.field_values,
        await svc.department_id_of(user.id),
    )


@user_router.post("/credentials/{credential_id}/revoke", summary="Revoke credential")
async def revoke_credential(
    credential_id: str,
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
    _: Any = Depends(require_permission("credentials")),
) -> dict[str, Any]:
    svc = _svc(server)
    return svc.revoke_credential(
        user.id,
        user.username,
        credential_id,
        await svc.department_id_of(user.id),
    )


@user_router.delete("/credentials/{credential_id}", summary="Delete credential")
async def delete_credential(
    credential_id: str,
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
    _: Any = Depends(require_permission("credentials")),
    force: bool = Query(default=False),
) -> dict[str, bool]:
    svc = _svc(server)
    svc.delete_credential(
        user.id,
        user.username,
        credential_id,
        await svc.department_id_of(user.id),
        force=force,
    )
    return {"ok": True}


class DialogSubmitBody(BaseModel):
    credential_version: int | None = Field(default=None, ge=1)
    credential_id: str | None = None
    field_values: dict[str, str] = Field(default_factory=dict)
    save: bool = Field(
        default=False, description="Keep this grant for future tasks on this expert."
    )


class DialogCredentialOption(BaseModel):
    base_url: str | None = None
    current_version: int
    credential_id: str
    display_name: str


class DialogTemplate(BaseModel):
    name: str
    owner_type: OwnerType
    kind: CredentialKind | Literal["private_fields"]
    fields: list[TemplateField]
    target_policy: TargetPolicy


class DialogRequestView(BaseModel):
    status: Literal["pending", "submitted", "cancelled"]
    skill: str = Field(description="Installed skill slug or selected MCP server name.")
    requirement_id: str | None = None
    template: DialogTemplate
    options: dict[str, list[DialogCredentialOption]]


class DialogSubmitResult(BaseModel):
    status: Literal["submitted", "cancelled", "expired"]


class DialogCancelResult(BaseModel):
    ok: bool


async def _dialog_request(server: Any, user: Any, request_id: str) -> tuple[Any, Any]:
    dialog = server.credential_broker.dialog
    row = await offload(dialog.repo.get, request_id, user.id)
    if not row:
        raise MossworkError.localized(ErrorCode.CREDENTIAL_NOT_FOUND)
    require_agent_row(row["agent_id"], user=user, as_user=None, server=server)
    return dialog, row


@user_router.get(
    "/credential-requests/{request_id}",
    summary="Read a chat credential request and available choices",
    response_model=DialogRequestView,
)
async def read_credential_request(
    request_id: str,
    request: Request,
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
    _: Any = Depends(require_permission("credentials")),
) -> dict[str, Any]:
    dialog, row = await _dialog_request(server, user, request_id)
    if dialog.connectors and row["consumer_id"].startswith("mcp:"):
        return cast(dict[str, Any], await offload(dialog.connectors.view, row))
    template = await dialog.checked(row)
    locale = resolve_request_locale(request)
    choices = await dialog.service.binding_options(user.id, locale, template.template_id)
    return {
        "status": row["status"],
        "skill": row["consumer_id"],
        "requirement_id": row["requirement_id"],
        "template": dialog.service.template_out(template, locale),
        "options": choices["options"],
    }


@user_router.post(
    "/credential-requests/{request_id}/submit",
    summary="Grant a credential to the waiting skill or MCP call",
    response_model=DialogSubmitResult,
    description="Submit an existing credential ID or private field values. The chat resumes with the request status only.",
)
async def submit_credential_request(
    request_id: str,
    body: DialogSubmitBody,
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
    _: Any = Depends(require_permission("credentials")),
) -> dict[str, str]:
    dialog, row = await _dialog_request(server, user, request_id)
    status = await dialog.submit(
        row,
        user.username,
        body.credential_id,
        body.field_values,
        body.save,
        body.credential_version,
    )
    return {"status": status}


@user_router.post(
    "/credential-requests/{request_id}/cancel",
    summary="Cancel a pending credential request",
    response_model=DialogCancelResult,
)
async def cancel_credential_request(
    request_id: str,
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
    _: Any = Depends(require_permission("credentials")),
) -> dict[str, bool]:
    dialog, _row = await _dialog_request(server, user, request_id)
    await offload(dialog.repo.cancel, request_id, user.id)
    return {"ok": True}


@user_router.get("/credential-bindings", summary="List my bindings")
async def list_bindings(
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
    _: Any = Depends(require_permission("credentials")),
    agent_id: str | None = Query(default=None),
) -> list[dict[str, Any]]:
    if agent_id:
        rows = await offload(
            server.services.credential_binding_repo.list_by_agent, agent_id, user_id=user.id
        )
        for slug in {
            r.consumer_id
            for r in rows
            if r.consumer_type == "agent_skill" and r.status == "active" and not r.scope_key
        }:
            await refresh_effective_bindings(server, agent_id, slug)
    return await _svc(server).list_bindings(user.id, agent_id=agent_id)


@user_router.get("/credential-bindings/options", summary="Binding candidates for a template")
async def binding_options(
    request: Request,
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
    _: Any = Depends(require_permission("credentials")),
    template_id: str = Query(),
) -> dict[str, Any]:
    return await _svc(server).binding_options(user.id, resolve_request_locale(request), template_id)


@user_router.post("/credential-bindings", status_code=201, summary="Create binding")
async def create_binding(
    body: BindingCreateBody,
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
    _: Any = Depends(require_permission("credentials")),
) -> dict[str, Any]:
    svc = _svc(server)
    if body.consumer_type == "agent_skill":
        if not body.agent_id or not body.consumer_id:
            raise MossworkError(ErrorCode.CREDENTIAL_BINDING_INVALID, "credential binding invalid")
        require_agent_owner_row(body.agent_id, user=user, as_user=None, server=server)
        meta = await _read_skill_metadata(server, body.agent_id, body.consumer_id)
        template_ref, digest = _skill_requirement_info(server, meta, body.requirement_id)
    else:
        template_ref, digest = None, ""
    department_id = await svc.department_id_of(user.id)
    return svc.create_binding(
        user_id=user.id,
        username=user.username,
        credential_id=body.credential_id,
        consumer_type=body.consumer_type,
        consumer_id=body.consumer_id,
        agent_id=body.agent_id,
        binding_alias=body.binding_alias,
        requirement_id=body.requirement_id,
        requirement_digest=digest,
        department_id=department_id,
        allowed_consumers=["agent_skill", "cron_job"],
        expected_template_id=template_ref,
    )


@user_router.delete("/credential-bindings/{binding_id}", summary="Delete a binding")
async def delete_binding(
    binding_id: str,
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
    _: Any = Depends(require_permission("credentials")),
) -> dict[str, bool]:
    _svc(server).delete_binding(user.id, user.username, binding_id)
    return {"ok": True}


# -------------------------------------------------------------------- admin


@admin_router.get("/credential-templates", summary="List all templates")
async def admin_list_templates(
    request: Request,
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
    _: Any = Depends(require_permission("credential_templates")),
) -> list[dict[str, Any]]:
    return _svc(server).list_templates(resolve_request_locale(request), include_all=True)


@admin_router.post("/credential-templates", status_code=201, summary="Create a template")
async def admin_create_template(
    body: TemplateCreateBody,
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
    _: Any = Depends(require_permission("credential_templates")),
) -> dict[str, Any]:
    return _svc(server).create_template(body, user.username)


@admin_router.get("/credential-templates/{template_id}", summary="Template detail")
async def admin_get_template(
    request: Request,
    template_id: str,
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
    _: Any = Depends(require_permission("credential_templates")),
) -> dict[str, Any]:
    svc = _svc(server)
    return await svc.template_detail(template_id, resolve_request_locale(request))


@admin_router.patch("/credential-templates/{template_id}", summary="Versioned template update")
async def admin_patch_template(
    body: TemplatePatchBody,
    template_id: str,
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
    _: Any = Depends(require_permission("credential_templates")),
) -> dict[str, Any]:
    return await _svc(server).patch_template(template_id, body, user.username)


@admin_router.post("/credential-templates/{template_id}/disable", summary="Disable a template")
async def admin_disable_template(
    template_id: str,
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
    _: Any = Depends(require_permission("credential_templates")),
    revision: int | None = Query(default=None),
) -> dict[str, Any]:
    return await _svc(server).disable_template(template_id, revision)


@admin_router.delete(
    "/credential-templates/{template_id}", summary="Delete a disabled, unreferenced template"
)
async def admin_delete_template(
    template_id: str,
    server: Any = Depends(get_server),
    _: Any = Depends(require_permission("credential_templates")),
    revision: int | None = Query(default=None),
) -> dict[str, bool]:
    await _svc(server).delete_template(template_id, revision)
    return {"ok": True}


@admin_router.get(
    "/credentials/{credential_id}", summary="Department or company credential metadata"
)
async def admin_get_credential(
    request: Request,
    credential_id: str,
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
    _: Any = Depends(require_permission("credential_templates")),
) -> dict[str, Any]:
    return await offload(
        _svc(server).admin_detail, user.id, resolve_request_locale(request), credential_id
    )


@admin_router.post("/credentials", status_code=201, summary="Create department/company credential")
async def admin_create_credential(
    body: CredentialCreateBody,
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
    _: Any = Depends(require_permission("credential_templates")),
) -> dict[str, Any]:
    return await _svc(server).create_org_credential(user.id, user.username, body)


@admin_router.get("/credentials", summary="List department/company credentials")
async def admin_list_credentials(
    request: Request,
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
    _: Any = Depends(require_permission("credential_templates")),
    scope_type: Literal["department", "company"] | None = Query(default=None),
) -> list[dict[str, Any]]:
    return _svc(server).list_admin_credentials(
        resolve_request_locale(request), scope_type=scope_type
    )


@admin_router.post("/credentials/{credential_id}/revoke", summary="Revoke an org credential")
async def admin_revoke_credential(
    credential_id: str,
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
    _: Any = Depends(require_permission("credential_templates")),
) -> dict[str, Any]:
    svc = _svc(server)
    row = svc._creds.get(credential_id)
    if row is None or row.scope_type == "user":
        raise MossworkError(ErrorCode.CREDENTIAL_NOT_FOUND, "credential not found or not visible")
    return svc.revoke_credential(user.id, user.username, credential_id, None, admin_path=True)


@admin_router.delete("/credentials/{credential_id}", summary="Delete an org credential")
async def admin_delete_credential(
    credential_id: str,
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
    _: Any = Depends(require_permission("credential_templates")),
    force: bool = Query(default=False),
) -> dict[str, bool]:
    svc = _svc(server)
    row = svc._creds.get(credential_id)
    if row is None or row.scope_type == "user":
        raise MossworkError(ErrorCode.CREDENTIAL_NOT_FOUND, "credential not found or not visible")
    svc.delete_credential(user.id, user.username, credential_id, None, force=force, admin_path=True)
    return {"ok": True}


def _require_org_credential_row(svc: Any, credential_id: str) -> Any:
    """Admin-path fetch limited to department/company credentials."""
    row = svc._creds.get(credential_id)
    if row is None or row.scope_type == "user":
        raise MossworkError(ErrorCode.CREDENTIAL_NOT_FOUND, "credential not found or not visible")
    return row


@admin_router.post("/credentials/{credential_id}/rotate", summary="Rotate an org credential")
async def admin_rotate_credential(
    body: RotateBody,
    credential_id: str,
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
    _: Any = Depends(require_permission("credential_templates")),
) -> dict[str, Any]:
    svc = _svc(server)
    _require_org_credential_row(svc, credential_id)
    return svc.rotate_credential(
        user.id, user.username, credential_id, body.field_values, None, admin_path=True
    )


@admin_router.post("/credentials/{credential_id}/test", summary="Test an org credential")
async def admin_test_credential(
    body: RotateBody | None,
    credential_id: str,
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
    _: Any = Depends(require_permission("credential_templates")),
) -> dict[str, Any]:
    svc = _svc(server)
    credential = _require_org_credential_row(svc, credential_id)
    status, text = await server.credential_broker.execute_test(
        credential=credential,
        username=user.username,
        field_values=body.field_values if body else None,
    )
    return {"status": status, "result": text[:4000]}


@admin_router.post(
    "/credentials/{credential_id}/oauth2/authorize",
    summary="Start OAuth2 authorization for an org credential",
)
async def admin_oauth2_authorize(
    credential_id: str,
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
    _: Any = Depends(require_permission("credential_templates")),
) -> dict[str, str]:
    svc = _svc(server)
    credential = _require_org_credential_row(svc, credential_id)
    url = await server.credential_broker.build_authorization_url(credential, user.id, user.username)
    return {"authorize_url": url}


@admin_router.get("/credential-audit", summary="Credential audit trail")
async def admin_credential_audit(
    user: Any = Depends(current_user),
    server: Any = Depends(get_server),
    _: Any = Depends(require_permission("credential_templates")),
    limit: int = Query(default=100, ge=1, le=500),
) -> list[dict[str, Any]]:
    return _svc(server).credential_audit(limit=limit)
