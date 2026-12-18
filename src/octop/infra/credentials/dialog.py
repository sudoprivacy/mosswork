"""Authorize one installed skill requirement from the authenticated conversation."""

from __future__ import annotations

import json
from contextvars import ContextVar
from typing import Any

from octop.infra.connectors.dialog import ConnectorDialog
from octop.infra.credentials.crypto import encrypt_payload
from octop.infra.credentials.fields import credential_values, expires_at_from_policy
from octop.infra.credentials.models import RotationPolicy, TargetPolicy, TemplateField
from octop.infra.credentials.requirements import runtime_bindings, skill_requirement_info
from octop.infra.credentials.vault import CREDENTIAL_FERNET_KEY
from octop.infra.db.repos._base import now_ts
from octop.infra.db.repos.credential_requests import CredentialRequestRepo
from octop.infra.db.repos.credentials import TemplateChanged
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.utils.asyncio import offload

credential_scope: ContextVar[str] = ContextVar("credential_scope", default="")


def valid_scope(binding: Any, scope: str) -> bool:
    return not binding.scope_key or (
        binding.scope_key == scope
        and binding.valid_until is not None
        and binding.valid_until > now_ts()
    )


class CredentialDialog:
    def __init__(self, services: Any, service: Any, skill_metadata: Any, connectors: Any = None):
        self.repo = CredentialRequestRepo(services.db)
        self.services = services
        self.service = service
        self.skill_metadata = skill_metadata
        self.connectors = ConnectorDialog(services, connectors) if connectors else None

    async def requirement(self, agent: str, slug: str, requirement: str) -> tuple[Any, str]:
        meta = await self.skill_metadata(agent, slug)
        template_id, digest, _ = await offload(
            skill_requirement_info, meta, self.services.credential_template_repo, requirement
        )
        template = await offload(self.services.credential_template_repo.get, template_id)
        if (
            not template
            or template.status != "active"
            or "agent_skill" not in json.loads(template.consumer_types_json)
        ):
            raise MossworkError.localized(ErrorCode.CREDENTIAL_BINDING_INVALID)
        return template, digest

    async def prepare(
        self, identity: tuple[Any, ...], *, confirm_call: bool = False
    ) -> dict[str, Any] | None:
        uid, agent, _thread, scope, _call_id, slug, requirement = identity
        if self.connectors and slug.startswith("mcp:"):
            return await offload(self.connectors.prepare, identity)
        row = await offload(self.repo.for_step, identity)
        if row:
            return row
        bindings = await runtime_bindings(
            self.services.credential_binding_repo,
            self.services.credential_template_repo,
            self.skill_metadata,
            agent,
            uid,
            slug=slug,
        )
        template, digest = await self.requirement(agent, slug, requirement)
        for binding in [] if confirm_call else bindings:
            if (
                binding.user_id != uid
                or binding.requirement_id != requirement
                or binding.requirement_digest != digest
                or binding.status != "active"
                or not valid_scope(binding, scope)
            ):
                continue
            credential = await offload(
                self.services.credential_repo.get_by_db_id, binding.credential_id
            )
            if (
                not credential
                or credential.status != "active"
                or credential.template_id != template.template_id
                or (credential.expires_at is not None and credential.expires_at <= now_ts())
            ):
                continue
            if credential.scope_type == "department":
                dept = await self.service.department_id_of(uid)
                links = await offload(
                    self.services.credential_repo.list_department_links, credential.id
                )
                if dept not in links:
                    continue
            elif credential.scope_type == "user" and credential.owner_user_id != uid:
                continue
            return None
        try:
            return await offload(
                self.repo.open, identity, template.template_id, template.version, digest
            )
        except TemplateChanged:
            raise MossworkError.localized(ErrorCode.CREDENTIAL_REQUIREMENT_CHANGED) from None

    async def checked(self, row: dict[str, Any]) -> Any:
        if self.connectors and row["consumer_id"].startswith("mcp:"):
            return await offload(self.connectors.checked, row)
        template, digest = await self.requirement(
            row["agent_id"], row["consumer_id"], row["requirement_id"]
        )
        if (template.template_id, template.version, digest) != (
            row["template_id"],
            row["template_version"],
            row["digest"],
        ):
            raise MossworkError.localized(ErrorCode.CREDENTIAL_REQUIREMENT_CHANGED)
        if row["expires_at"] <= now_ts():
            raise MossworkError.localized(ErrorCode.CREDENTIAL_EXPIRED)
        return template

    async def submit(
        self,
        row: dict[str, Any],
        username: str,
        credential_id: str | None,
        fields: dict[str, str],
        save: bool,
        credential_version: int | None = None,
    ) -> str:
        if self.connectors and row["consumer_id"].startswith("mcp:"):
            if credential_id:
                raise MossworkError.localized(ErrorCode.CREDENTIAL_BINDING_INVALID)
            return await offload(self.connectors.submit, row, fields, save)
        template = await self.checked(row)
        if row["status"] != "pending":
            return str(row["status"])
        blob = credential = None
        expires = None
        if credential_id and not fields:
            dept = await self.service.department_id_of(row["user_id"])
            item = await offload(
                self.service.get_credential_row, row["user_id"], credential_id, dept
            )
            if (
                item.template_id != template.template_id
                or item.current_version != credential_version
                or item.status != "active"
                or (item.expires_at and item.expires_at <= now_ts())
            ):
                raise MossworkError.localized(ErrorCode.CREDENTIAL_BINDING_INVALID)
            credential = item.id
        elif (
            not credential_id
            and fields
            and template.owner_type == "user"
            and template.kind != "oauth2"
        ):
            schema = [TemplateField.model_validate(f) for f in json.loads(template.fields_json)]
            values = credential_values(
                schema, TargetPolicy.model_validate_json(template.target_policy_json), fields
            )
            blob = await offload(
                encrypt_payload, self.services.secret_repo, CREDENTIAL_FERNET_KEY, values
            )
            expires = expires_at_from_policy(
                RotationPolicy.model_validate_json(template.rotation_policy_json or "{}"), now_ts()
            )
        else:
            raise MossworkError.localized(ErrorCode.CREDENTIAL_BINDING_INVALID)
        return await offload(
            self.repo.submit,
            row,
            blob=blob,
            credential=credential,
            credential_version=credential_version,
            username=username,
            save=save,
            expires=expires,
        )
