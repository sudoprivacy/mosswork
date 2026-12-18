"""CredentialService — the single orchestration entry behind the routers.

Everything a router does goes through here so visibility rules, scope checks
and audit stay in one place. Routers never touch the vault or repos directly.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from contextlib import AbstractAsyncContextManager, contextmanager, nullcontext
from typing import Any

from octop.infra.communication.bridge import CommunicationBridge
from octop.infra.credentials.fields import (
    address_field,
    credential_values,
    expires_at_from_policy,
    require_auth_fields,
    validate_consumer_types,
    validate_kind,
    validate_owner_type,
    validate_target_policy,
    validate_template_fields,
    validate_test_operation,
)
from octop.infra.credentials.models import (
    CredentialCreateBody,
    LocalizedText,
    RotationPolicy,
    TargetPolicy,
    TemplateCreateBody,
    TemplateField,
    TemplatePatchBody,
    TestOperation,
)
from octop.infra.credentials.policy_digest import policy_digest
from octop.infra.credentials.rotation_reminder import due_basis
from octop.infra.credentials.ssrf_guard import SERVICE_HTTPS
from octop.infra.credentials.vault import CredentialVault, make_vault_ref
from octop.infra.db.repos._base import now_ts
from octop.infra.db.repos.audit import AuditRepo
from octop.infra.db.repos.credentials import (
    CredentialBindingRepo,
    CredentialBindingRow,
    CredentialRepo,
    CredentialRow,
    CredentialTemplateRepo,
    CredentialTemplateRow,
    TemplateChanged,
    TemplateIdExists,
)
from octop.infra.errors import ErrorCode, MossworkError


def _localized(raw: str, locale: str) -> str:
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return ""
    if not isinstance(value, dict):
        return ""
    return str(value.get(locale) or value.get("zh") or value.get("en") or "")


def _patch_text(raw: str, patch: LocalizedText) -> str:
    previous = LocalizedText.model_validate_json(raw or "{}")
    return previous.model_copy(update=patch.model_dump(exclude_unset=True)).model_dump_json()


def _parse_fields(fields_json: str | None) -> list[TemplateField]:
    try:
        parsed = json.loads(fields_json or "[]")
    except (TypeError, ValueError):
        return []
    out: list[TemplateField] = []
    for item in parsed if isinstance(parsed, list) else []:
        try:
            out.append(TemplateField.model_validate(item))
        except Exception:
            continue
    return out


def conflict(issue: str, **details: Any) -> MossworkError:
    return MossworkError(
        ErrorCode.CREDENTIAL_TEMPLATE_INVALID,
        issue,
        status=409,
        details={"issue": issue, "reason": issue, **details},
    )


@contextmanager
def checked_write() -> Iterator[None]:
    try:
        yield
    except TemplateChanged:
        raise conflict("template_changed") from None


class CredentialService:
    def __init__(
        self,
        *,
        template_repo: CredentialTemplateRepo,
        credential_repo: CredentialRepo,
        binding_repo: CredentialBindingRepo,
        vault: CredentialVault,
        audit: AuditRepo,
        bridge: CommunicationBridge | None = None,
    ) -> None:
        self._templates = template_repo
        self._creds = credential_repo
        self._bindings = binding_repo
        self._vault = vault
        self._audit = audit
        self._bridge = bridge
        self.guard_template: Callable[[str], AbstractAsyncContextManager[None]] = lambda _: (
            nullcontext()
        )

    # ------------------------------------------------------------------ dept
    async def department_id_of(self, user_id: int) -> str | None:
        """Fresh organization authority; never trusts a browser-submitted dept."""
        if self._bridge is None or not self._bridge.enabled:
            return None
        membership = await self._bridge.resource_membership(user_id)
        dept = membership.get("department_id")
        return str(dept) if dept else None

    async def require_department_source(self) -> None:
        if self._bridge is None or not self._bridge.enabled:
            raise MossworkError(
                ErrorCode.CREDENTIAL_DEPARTMENT_UNAVAILABLE, "organization service unavailable"
            )

    async def organization_department_ids(self, actor_id: int) -> set[str]:
        await self.require_department_source()
        assert self._bridge is not None
        data = await self._bridge.organization_request(
            actor_id, "credentials", "GET", "/organization/departments", {}
        )
        items = data.get("items") if isinstance(data, dict) else None
        if not isinstance(items, list):
            items = data if isinstance(data, list) else []
        ids: set[str] = set()
        for item in items:
            if isinstance(item, dict) and item.get("department_id"):
                ids.add(str(item["department_id"]))
        return ids

    # ------------------------------------------------------------- templates
    def _require_template(self, template_id: str) -> CredentialTemplateRow:
        row = self._templates.get(template_id)
        if row is None:
            raise MossworkError(
                ErrorCode.CREDENTIAL_TEMPLATE_NOT_FOUND, "credential template not found"
            )
        return row

    def _check_network(self, policy: TargetPolicy) -> None:
        if policy.network_scope == "loopback_test":
            raise MossworkError.localized(
                ErrorCode.CREDENTIAL_TEMPLATE_INVALID,
                reason="HTTPS",
                details={"issue": "base_url_https"},
            )

    def template_reserved(self, key: str, kind: str, delivery: str) -> bool:
        row = self._templates.get(key)
        if row and (row.kind != kind or row.delivery != delivery or row.owner_type != "user"):
            import logging

            logging.getLogger(__name__).warning("Incompatible skill template %s retained", key)
        return row is not None or self._templates.reserved(key)

    def create_template(
        self, body: TemplateCreateBody, actor: str, *, delivery: str = "brokered_http"
    ) -> dict[str, Any]:
        template_id = body.template_id
        validate_kind(body.kind)
        validate_owner_type(body.owner_type)
        fields = validate_template_fields(body.kind, body.fields)
        self._check_network(body.target_policy)
        if not body.target_policy.base_url:
            if not fields or fields[0].input_type != "url":
                raise MossworkError.localized(
                    ErrorCode.CREDENTIAL_TEMPLATE_INVALID,
                    reason="base_url",
                    details={"issue": "base_url_https"},
                )
            body.target_policy.network_scope = SERVICE_HTTPS
            body.target_policy.allowed_path_prefixes = body.target_policy.allowed_path_prefixes or [
                "/"
            ]
        elif body.target_policy.network_scope == SERVICE_HTTPS:
            raise conflict("template_changed")
        validate_target_policy(body.kind, body.target_policy)
        validate_test_operation(body.target_policy, body.test_operation)
        consumers = validate_consumer_types(list(body.consumer_types))
        require_auth_fields(body.kind, fields)
        try:
            if template_id == self._LEGACY_TEMPLATE_ID or self._templates.reserved(template_id):
                raise TemplateIdExists(template_id)
            row = self._templates.create(
                template_id=template_id,
                owner_type=body.owner_type,
                name_json=body.name.model_dump_json(),
                description_json=body.description.model_dump_json(),
                kind=body.kind,
                delivery=delivery,
                fields_json=json.dumps([f.model_dump() for f in fields], ensure_ascii=False),
                target_policy_json=body.target_policy.model_dump_json(),
                consumer_types_json=json.dumps(consumers),
                test_operation_json=(
                    body.test_operation.model_dump_json() if body.test_operation else None
                ),
                rotation_policy_json=body.rotation_policy.model_dump_json(),
                created_by=actor,
            )
        except TemplateIdExists:
            raise MossworkError(
                ErrorCode.CREDENTIAL_TEMPLATE_INVALID,
                f"template_id already exists: {template_id}",
                details={
                    "reason": "template_id already exists",
                    "issue": "template_id_exists",
                },
            ) from None
        self._audit.admin_event(
            "credential.template.create",
            target=row.template_id,
            payload=json.dumps(
                {"kind": row.kind, "owner_type": row.owner_type, "version": row.version}
            ),
        )
        return self.template_out(row, "zh")

    async def template_detail(self, key: str, locale: str) -> dict[str, Any]:
        row = self._require_template(key)
        counts = self._templates.dependencies(key)
        if row.template_id == self._LEGACY_TEMPLATE_ID:
            counts["system"] = 1
        return {**self.template_out(row, locale), "dependencies": counts}

    def _editable(self, key: str, revision: int | None) -> CredentialTemplateRow:
        row = self._require_template(key)
        if row.template_id == self._LEGACY_TEMPLATE_ID:
            raise conflict("template_system")
        if revision is not None and revision != row.revision:
            raise conflict("template_changed")
        return row

    async def _change(
        self,
        row: CredentialTemplateRow,
        changes: dict[str, Any],
        *,
        check: bool,
        event: str,
        fields: list[TemplateField] | None = None,
    ) -> None:
        async with self.guard_template(row.template_id) if check else nullcontext():
            with checked_write(), self._templates.change(row, changes, check) as counts:
                if counts:
                    raise conflict("template_used", dependencies=counts)
                if (
                    fields is not None
                    and (check or event == "enable")
                    and changes.get("status", row.status) == "active"
                ):
                    require_auth_fields(row.kind, fields)
        self._audit.admin_event(
            "credential.template." + event,
            target=row.template_id,
            payload=json.dumps(
                {
                    "version": changes.get("version", row.version),
                    "status": changes.get("status", row.status),
                }
            ),
        )

    async def patch_template(
        self, template_id: str, body: TemplatePatchBody, actor: str
    ) -> dict[str, Any]:
        row = self._editable(template_id, body.revision)
        updates: dict[str, Any] = {}
        if body.status is not None:
            if (
                body.model_fields_set - {"status", "revision"}
                or body.status != "active"
                or row.status not in {"disabled", "deprecated"}
            ):
                raise conflict("template_changed")
            updates["status"] = "active"
        for attr in ("name", "description"):
            value = getattr(body, attr)
            if value is not None:
                col = attr + "_json"
                updates[col] = _patch_text(getattr(row, col), value)
        fields = (
            body.fields
            if body.fields is not None
            else [TemplateField.model_validate(f) for f in json.loads(row.fields_json)]
        )
        policy = body.target_policy or TargetPolicy.model_validate_json(row.target_policy_json)
        prior = TargetPolicy.model_validate_json(row.target_policy_json)
        self._check_network(policy)
        if prior.network_scope != SERVICE_HTTPS and policy.network_scope == SERVICE_HTTPS:
            raise conflict("template_changed")
        if prior.network_scope == SERVICE_HTTPS:
            if (
                not fields
                or fields[0].input_type != "url"
                or policy.base_url
                or policy.network_scope == "loopback_test"
            ):
                raise conflict("template_changed")
            policy.network_scope = SERVICE_HTTPS
            policy.allowed_path_prefixes = prior.allowed_path_prefixes
        elif body.target_policy and not policy.base_url:
            policy.base_url = prior.base_url
            policy.allowed_path_prefixes = prior.allowed_path_prefixes
            policy.network_scope = prior.network_scope
        test = (
            body.test_operation
            if "test_operation" in body.model_fields_set
            else (
                TestOperation.model_validate_json(row.test_operation_json)
                if row.test_operation_json
                else None
            )
        )
        core: dict[str, Any] = {}
        for attr in (
            "fields",
            "target_policy",
            "consumer_types",
            "test_operation",
            "rotation_policy",
        ):
            if attr not in body.model_fields_set:
                continue
            raw = body.model_dump(mode="json")[attr]
            if raw is None and attr != "test_operation":
                continue
            col = attr + "_json"
            old = json.loads(getattr(row, col) or "null")
            if attr == "fields":
                old = [TemplateField.model_validate(f).model_dump() for f in old]
            elif attr == "target_policy":
                old = TargetPolicy.model_validate(old).model_dump()
            elif attr == "rotation_policy":
                old = RotationPolicy.model_validate(old or {}).model_dump()
            if raw != old:
                core[col] = json.dumps(raw, ensure_ascii=False) if raw is not None else None
        if core:
            updates.update(core)
            updates["version"] = row.version + 1
        if core or body.status:
            validate_template_fields(row.kind, fields)
            validate_target_policy(row.kind, policy)
            validate_test_operation(policy, test)
            validate_consumer_types(
                list(body.consumer_types)
                if body.consumer_types is not None
                else json.loads(row.consumer_types_json)
            )
        if updates:
            await self._change(
                row,
                updates,
                check=bool(core),
                event="enable" if body.status else "update",
                fields=fields,
            )
        return self.template_out(self._require_template(template_id), "zh")

    async def disable_template(
        self, template_id: str, revision: int | None = None
    ) -> dict[str, Any]:
        row = self._editable(template_id, revision)
        if row.status != "active":
            raise conflict("template_changed")
        await self._change(row, {"status": "disabled"}, check=True, event="disable")
        return self.template_out(self._require_template(template_id), "zh")

    async def delete_template(self, template_id: str, revision: int | None = None) -> None:
        row = self._editable(template_id, revision)
        if row.status != "disabled":
            raise conflict("template_disable_first")
        await self._change(row, {"deleted_at": now_ts()}, check=True, event="delete")

    def template_out(self, row: CredentialTemplateRow, locale: str) -> dict[str, Any]:
        try:
            policy = TargetPolicy.model_validate_json(row.target_policy_json or "{}")
        except Exception:
            policy = TargetPolicy()
        try:
            rotation = RotationPolicy.model_validate_json(row.rotation_policy_json or "{}")
        except Exception:
            rotation = RotationPolicy()
        try:
            fields = json.loads(row.fields_json or "[]")
        except (TypeError, ValueError):
            fields = []
        if (
            row.delivery != "legacy_connector"
            and policy.base_url
            and policy.network_scope != "loopback_test"
            and not any(f.get("input_type") == "url" or f.get("key") == "base_url" for f in fields)
        ):
            fields.insert(0, address_field(policy.base_url).model_dump())
        return {
            "template_id": row.template_id,
            "version": row.version,
            "revision": row.revision,
            "owner_type": row.owner_type,
            "name": _localized(row.name_json, locale),
            "description": _localized(row.description_json, locale),
            "kind": row.kind,
            "delivery": row.delivery,
            "fields": fields,
            "target_policy": policy.model_dump(),
            "consumer_types": json.loads(row.consumer_types_json or "[]"),
            "test_operation": (
                json.loads(row.test_operation_json) if row.test_operation_json else None
            ),
            "rotation_policy": rotation.model_dump(),
            "status": row.status,
            "created_by": row.created_by,
            "created_at": row.created_at,
            "updated_at": row.updated_at,
        }

    def list_templates(self, locale: str, *, include_all: bool) -> list[dict[str, Any]]:
        rows = self._templates.list()
        if not include_all:
            rows = [r for r in rows if r.owner_type == "user"]
        return [self.template_out(r, locale) for r in rows]

    # ----------------------------------------------------------- credentials
    def get_credential_row(
        self, user_id: int, credential_id: str, department_id: str | None
    ) -> CredentialRow:
        """Visibility-checked row fetch for broker-facing endpoints."""
        return self._require_credential(
            credential_id, visible_to=user_id, department_id=department_id
        )

    def _require_credential(
        self, credential_id: str, *, visible_to: int, department_id: str | None
    ) -> CredentialRow:
        row = self._creds.get(credential_id)
        if row is None or row.status == "deleted":
            raise MossworkError(
                ErrorCode.CREDENTIAL_NOT_FOUND, "credential not found or not visible"
            )
        visible_ids = {c.id for c in self._creds.list_visible(visible_to, department_id)}
        if row.id not in visible_ids:
            raise MossworkError(
                ErrorCode.CREDENTIAL_NOT_FOUND, "credential not found or not visible"
            )
        return row

    async def create_user_credential(
        self, user_id: int, username: str, body: CredentialCreateBody
    ) -> dict[str, Any]:
        template = self._require_template(body.template_id)
        if template.status != "active":
            raise MossworkError(
                ErrorCode.CREDENTIAL_TEMPLATE_INVALID,
                "template is not active",
                details={"reason": "template is not active", "issue": "template_not_active"},
            )
        if template.owner_type != "user":
            # Even admins must not create user-owned credentials for others.
            raise MossworkError(
                ErrorCode.CREDENTIAL_SCOPE_DENIED, "not allowed for this credential scope"
            )
        return await self._store_credential(
            template=template,
            owner_user_id=user_id,
            body=body,
            scope="user",
            department_ids=[],
            actor=username,
        )

    async def create_org_credential(
        self, admin_id: int, username: str, body: CredentialCreateBody
    ) -> dict[str, Any]:
        template = self._require_template(body.template_id)
        if template.status != "active":
            raise MossworkError(
                ErrorCode.CREDENTIAL_TEMPLATE_INVALID,
                "template is not active",
                details={"reason": "template is not active", "issue": "template_not_active"},
            )
        if template.owner_type == "user":
            raise MossworkError(
                ErrorCode.CREDENTIAL_SCOPE_DENIED, "not allowed for this credential scope"
            )
        department_ids: list[str] = []
        if template.owner_type == "department":
            department_ids = sorted({d.strip() for d in body.department_ids if d.strip()})
            if not department_ids:
                raise MossworkError(
                    ErrorCode.CREDENTIAL_TEMPLATE_INVALID,
                    "department credentials require department_ids",
                    details={
                        "reason": "department credentials require department_ids",
                        "issue": "department_ids_required",
                    },
                )
            known = await self.organization_department_ids(admin_id)
            unknown = sorted(set(department_ids) - known)
            if unknown:
                raise MossworkError(
                    ErrorCode.CREDENTIAL_TEMPLATE_INVALID,
                    f"unknown departments: {unknown}",
                    details={
                        "reason": f"unknown departments: {unknown}",
                        "issue": "departments_unknown",
                    },
                )
        return await self._store_credential(
            template=template,
            owner_user_id=admin_id,
            body=body,
            scope=template.owner_type,
            department_ids=department_ids,
            actor=username,
        )

    async def _store_credential(
        self,
        *,
        template: CredentialTemplateRow,
        owner_user_id: int,
        body: CredentialCreateBody,
        scope: str,
        department_ids: list[str],
        actor: str,
    ) -> dict[str, Any]:
        parsed_fields = _parse_fields(template.fields_json)
        values = credential_values(
            parsed_fields,
            TargetPolicy.model_validate_json(template.target_policy_json),
            body.field_values,
        )
        try:
            rotation = RotationPolicy.model_validate_json(template.rotation_policy_json or "{}")
        except Exception:
            rotation = RotationPolicy()
        with checked_write():
            row = self._creds.create(
                template_id=template.template_id,
                owner_user_id=owner_user_id,
                display_name=body.display_name.strip()[:200],
                scope_type=scope,
                expires_at=expires_at_from_policy(rotation, now_ts()),
                created_by=actor,
                template_version=template.version,
            )
        if department_ids:
            self._creds.set_department_links(row.id, department_ids)
        self._vault.put_version(row.id, 1, dict(values))
        self._audit.user_event(
            actor,
            "credential.create",
            target=row.credential_id,
            payload=json.dumps({"scope": scope, "template_id": template.template_id}),
        )
        return self.credential_out(row, template, "zh")

    def rotate_credential(
        self,
        user_id: int,
        username: str,
        credential_id: str,
        field_values: dict[str, str],
        department_id: str | None,
        *,
        admin_path: bool = False,
    ) -> dict[str, Any]:
        if admin_path:
            row = self._creds.get(credential_id)
            if row is None:
                raise MossworkError(
                    ErrorCode.CREDENTIAL_NOT_FOUND, "credential not found or not visible"
                )
        else:
            row = self._require_credential(
                credential_id, visible_to=user_id, department_id=department_id
            )
        if row.scope_type != "user" and row.owner_user_id != user_id:
            raise MossworkError(
                ErrorCode.CREDENTIAL_SCOPE_DENIED, "not allowed for this credential scope"
            )
        template = self._require_template(row.template_id)
        if template.status != "active":
            raise conflict("template_not_active")
        parsed_fields = _parse_fields(template.fields_json)
        values = credential_values(
            parsed_fields,
            TargetPolicy.model_validate_json(template.target_policy_json),
            field_values,
        )
        changed = (
            "base_url" in values
            and not any(f.key == "base_url" and f.input_type != "url" for f in parsed_fields)
            and self.service_address(row, template) != values["base_url"]
        )
        if changed:
            for f in parsed_fields:
                if f.auth_role and not values.get(f.key):
                    raise MossworkError.localized(ErrorCode.CREDENTIAL_FIELD_INVALID)
        new_version = row.current_version + 1
        with checked_write():
            self._vault.put_version(
                row.id, new_version, dict(values), advance=template, manual=True, invalidate=changed
            )
        self._audit.user_event(
            username,
            "credential.rotate",
            target=row.credential_id,
            payload=json.dumps({"version": new_version}),
        )
        fresh = self._creds.get(credential_id)
        assert fresh is not None
        return self.credential_out(fresh, template, "zh")

    def revoke_credential(
        self,
        user_id: int,
        username: str,
        credential_id: str,
        department_id: str | None,
        *,
        admin_path: bool = False,
    ) -> dict[str, Any]:
        if admin_path:
            # Admin manage endpoints: no personal-visibility check (an admin
            # without a department must still manage department credentials).
            row = self._creds.get(credential_id)
            if row is None:
                raise MossworkError(
                    ErrorCode.CREDENTIAL_NOT_FOUND, "credential not found or not visible"
                )
        else:
            row = self._require_credential(
                credential_id, visible_to=user_id, department_id=department_id
            )
            if row.scope_type != "user" and row.owner_user_id != user_id:
                raise MossworkError(
                    ErrorCode.CREDENTIAL_SCOPE_DENIED,
                    "not allowed for this credential scope",
                )
        self._creds.set_status(row.id, "revoked")
        self._bindings.revoke_active_by_credential(row.id)
        self._audit.user_event(username, "credential.revoke", target=row.credential_id)
        fresh = self._creds.get(credential_id)
        template = self._require_template(row.template_id)
        assert fresh is not None
        return self.credential_out(fresh, template, "zh")

    def delete_credential(
        self,
        user_id: int,
        username: str,
        credential_id: str,
        department_id: str | None,
        *,
        force: bool,
        admin_path: bool = False,
    ) -> None:
        if admin_path:
            row = self._creds.get(credential_id)
            if row is None:
                raise MossworkError(
                    ErrorCode.CREDENTIAL_NOT_FOUND, "credential not found or not visible"
                )
        else:
            row = self._require_credential(
                credential_id, visible_to=user_id, department_id=department_id
            )
            if row.scope_type != "user" and row.owner_user_id != user_id:
                raise MossworkError(
                    ErrorCode.CREDENTIAL_SCOPE_DENIED,
                    "not allowed for this credential scope",
                )
        active = [b for b in self._bindings.list_by_credential(row.id) if b.status == "active"]
        if active and not force:
            raise MossworkError(
                ErrorCode.CREDENTIAL_BINDING_INVALID,
                "credential still has active bindings; retry with force",
                status=409,
            )
        if active:
            self._bindings.revoke_active_by_credential(row.id)
        self._creds.delete(row.id)
        self._audit.user_event(username, "credential.delete", target=credential_id)

    def service_address(self, row: CredentialRow, template: CredentialTemplateRow) -> str:
        policy = TargetPolicy.model_validate_json(template.target_policy_json or "{}")
        if policy.network_scope == "loopback_test" or any(
            f.key == "base_url" and f.input_type != "url"
            for f in _parse_fields(template.fields_json)
        ):
            return policy.base_url
        current = self._creds.get_current_version(row.id)
        if not current or current.version != row.current_version:
            raise conflict("template_changed")
        payload = self._vault.resolve_for_broker(
            make_vault_ref(current.credential_version_id), row.id
        )
        return str(payload.get("base_url", policy.base_url))

    def credential_out(
        self,
        row: CredentialRow,
        template: CredentialTemplateRow | None,
        locale: str,
        *,
        department_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        out: dict[str, Any] = {
            "credential_id": row.credential_id,
            "template_id": row.template_id,
            "owner_user_id": row.owner_user_id,
            "display_name": row.display_name,
            "scope_type": row.scope_type,
            "status": row.status,
            "current_version": row.current_version,
            "expires_at": row.expires_at,
            "created_at": row.created_at,
            "updated_at": row.updated_at,
            "rotated_at": row.rotated_at,
            "rotation_due": due_basis(row, template, now_ts()) is not None,
            "binding_count": len(
                [b for b in self._bindings.list_by_credential(row.id) if b.status == "active"]
            ),
        }
        if department_ids is not None:
            out["department_ids"] = department_ids
        if template is not None:
            out["testable"] = bool(
                template.test_operation_json
                and TestOperation.model_validate_json(template.test_operation_json).path.strip()
            )
            out["kind"] = template.kind
            if row.status == "active" and template.delivery != "legacy_connector":
                out["base_url"] = self.service_address(row, template)
            out["template_name"] = _localized(template.name_json, locale)
            out["template_status"] = template.status
            if template.kind == "oauth2":
                # Boolean-only status label; payload material never leaves the vault.
                out["oauth2_authorized"] = self._vault.has_oauth2_token(row.id, row.current_version)
        return out

    async def list_credentials(self, user_id: int, locale: str) -> list[dict[str, Any]]:
        department_id = await self.department_id_of(user_id)
        rows = self._creds.list_visible(user_id, department_id)
        templates = {t.template_id: t for t in self._templates.list()}
        return [self.credential_out(r, templates.get(r.template_id), locale) for r in rows]

    async def get_credential(self, user_id: int, locale: str, credential_id: str) -> dict[str, Any]:
        department_id = await self.department_id_of(user_id)
        row = self._require_credential(
            credential_id, visible_to=user_id, department_id=department_id
        )
        return self._detail(row, user_id, locale)

    def admin_detail(self, user_id: int, locale: str, credential_id: str) -> dict[str, Any]:
        row = self._creds.get(credential_id)
        if not row or row.scope_type not in {"company", "department"} or row.status == "deleted":
            raise MossworkError.localized(ErrorCode.CREDENTIAL_NOT_FOUND)
        return self._detail(row, user_id, locale)

    def _detail(self, row: CredentialRow, user_id: int, locale: str) -> dict[str, Any]:
        template = self._require_template(row.template_id)
        out = self.credential_out(row, template, locale)
        fields = _parse_fields(template.fields_json)
        states = self._vault.field_status(row.id, row.current_version, [f.key for f in fields])
        out["fields"] = [
            {
                "key": f.key,
                "label": getattr(f.label, locale, "") or f.label.zh or f.label.en or f.key,
                "configured": states[f.key],
            }
            for f in fields
        ]
        if row.scope_type == "department":
            out["department_ids"] = self._creds.list_department_links(row.id)
        out["bindings"] = [
            self.binding_out(b)
            for b in self._bindings.list_by_credential(row.id)
            if b.user_id == user_id and not b.scope_key
        ]
        out["binding_count"] = sum(b["status"] == "active" for b in out["bindings"])
        return out

    def list_admin_credentials(
        self, locale: str, *, scope_type: str | None = None
    ) -> list[dict[str, Any]]:
        rows = self._creds.list_admin(scope_type=scope_type)
        templates = {t.template_id: t for t in self._templates.list()}
        out = []
        for r in rows:
            if r.scope_type == "user":
                continue
            item = self.credential_out(r, templates.get(r.template_id), locale)
            if r.scope_type == "department":
                item["department_ids"] = self._creds.list_department_links(r.id)
            out.append(item)
        return out

    # -------------------------------------------------------------- bindings
    def binding_out(self, b: CredentialBindingRow) -> dict[str, Any]:
        return {
            "binding_id": b.binding_id,
            "credential_id": b.credential_id,
            "consumer_type": b.consumer_type,
            "consumer_id": b.consumer_id,
            "agent_id": b.agent_id,
            "binding_alias": b.binding_alias,
            "requirement_id": b.requirement_id,
            "status": b.status,
            "created_at": b.created_at,
            "updated_at": b.updated_at,
        }

    async def binding_options(
        self,
        user_id: int,
        locale: str,
        template_id: str,
    ) -> dict[str, Any]:
        department_id = await self.department_id_of(user_id)
        rows = self._creds.list_visible(user_id, department_id)
        matching = [r for r in rows if r.template_id == template_id]
        template = self._templates.get(template_id)
        groups: dict[str, list[dict[str, Any]]] = {
            "mine": [],
            "department": [],
            "company": [],
        }
        now = now_ts()
        if not template or template.status != "active":
            return {"template_id": template_id, "options": groups}
        for r in matching:
            if r.status != "active" or (r.expires_at is not None and r.expires_at <= now):
                continue
            bucket = groups.get("mine" if r.scope_type == "user" else r.scope_type)
            if bucket is None:
                continue
            bucket.append(self.credential_out(r, template, locale))
        return {"template_id": template_id, "options": groups}

    def create_binding(
        self,
        *,
        user_id: int,
        username: str,
        credential_id: str,
        consumer_type: str,
        consumer_id: str,
        agent_id: str | None,
        binding_alias: str,
        requirement_id: str | None,
        requirement_digest: str,
        department_id: str | None,
        allowed_consumers: list[str],
        expected_template_id: str | None = None,
    ) -> dict[str, Any]:
        # 1. visibility (same SQL as listing)
        row = self._require_credential(
            credential_id, visible_to=user_id, department_id=department_id
        )
        # 2/3. template match + status
        template = self._require_template(row.template_id)
        if expected_template_id is not None and row.template_id != expected_template_id:
            raise MossworkError(ErrorCode.CREDENTIAL_BINDING_INVALID, "credential binding invalid")
        if template.status != "active" or row.status != "active":
            raise MossworkError(ErrorCode.CREDENTIAL_BINDING_INVALID, "credential binding invalid")
        # 4. (agent ownership is checked by the router before this call)
        # 5. consumer type allowed by template
        consumers = json.loads(template.consumer_types_json or "[]")
        if consumer_type not in consumers or consumer_type not in allowed_consumers:
            raise MossworkError(ErrorCode.CREDENTIAL_BINDING_INVALID, "credential binding invalid")
        if row.expires_at is not None and row.expires_at <= now_ts():
            raise MossworkError(ErrorCode.CREDENTIAL_EXPIRED, "credential expired")
        if consumer_type == "cron_job" and not requirement_digest:
            # cron bindings carry the template policy snapshot as their digest
            requirement_digest = policy_digest(
                template.kind,
                TargetPolicy.model_validate_json(template.target_policy_json or "{}"),
            )
        previous = None
        if consumer_type == "agent_skill":
            if (
                not agent_id
                or not requirement_id
                or not expected_template_id
                or not requirement_digest
            ):
                raise MossworkError.localized(ErrorCode.CREDENTIAL_BINDING_INVALID)
            for existing in self._bindings.list_by_consumer(
                consumer_type=consumer_type, consumer_id=consumer_id, agent_id=agent_id
            ):
                if existing.user_id != user_id or existing.scope_key:
                    continue
                if existing.binding_alias == binding_alias:
                    if existing.requirement_id != requirement_id:
                        raise MossworkError.localized(ErrorCode.CREDENTIAL_BINDING_INVALID)
                    previous = existing
                elif existing.requirement_id == requirement_id and existing.status == "active":
                    raise MossworkError.localized(ErrorCode.CREDENTIAL_BINDING_INVALID)
        elif agent_id and self._bindings.has_active_alias_conflict(
            agent_id=agent_id, binding_alias=binding_alias, user_id=user_id
        ):
            raise MossworkError.localized(ErrorCode.CREDENTIAL_BINDING_INVALID)
        with checked_write():
            binding = self._bindings.create_or_replace(
                credential_db_id=row.id,
                credential_version=row.current_version,
                consumer_type=consumer_type,
                consumer_id=consumer_id,
                agent_id=agent_id,
                user_id=user_id,
                requirement_id=requirement_id,
                requirement_digest=requirement_digest,
                binding_alias=binding_alias,
                created_by=username,
                template=template,
            )
        self._audit.user_event(
            username,
            "credential.binding.replace" if previous else "credential.binding.create",
            target=binding.binding_id,
            payload=json.dumps(
                {
                    "credential_id": row.credential_id,
                    "consumer_type": consumer_type,
                    "alias": binding_alias,
                }
            ),
        )
        return self.binding_out(binding)

    async def list_bindings(
        self,
        user_id: int,
        *,
        agent_id: str | None = None,
    ) -> list[dict[str, Any]]:
        department_id = await self.department_id_of(user_id)
        visible_ids = {c.id for c in self._creds.list_visible(user_id, department_id)}
        rows = (
            self._bindings.list_by_agent(agent_id, user_id=user_id)
            if agent_id
            else [
                b
                for cid in visible_ids
                for b in self._bindings.list_by_credential(cid)
                if b.user_id == user_id
            ]
        )
        return [self.binding_out(b) for b in rows if not b.scope_key]

    def delete_binding(self, user_id: int, username: str, binding_id: str) -> None:
        row = self._bindings.get(binding_id)
        if row is None or row.user_id != user_id:
            raise MossworkError(
                ErrorCode.CREDENTIAL_BINDING_NOT_FOUND, "credential binding not found"
            )
        self._bindings.delete(binding_id)
        self._audit.user_event(username, "credential.binding.delete", target=binding_id)

    # ------------------------------------------------------------- connector
    _LEGACY_TEMPLATE_ID = "connector-legacy"

    def store_connector_secret(
        self,
        *,
        instance_id: str,
        owner_user_id: int,
        payload: dict[str, Any],
        username: str,
    ) -> str:
        """E pathway: park a connector payload in the vault, return its ref.

        The payload rides under a generic per-deployment template so the
        migration needs no per-kind mapping; nothing here is ever echoed back.
        """
        template = self._templates.get(self._LEGACY_TEMPLATE_ID)
        if template is None:
            template = self._templates.create(
                template_id=self._LEGACY_TEMPLATE_ID,
                owner_type="user",
                name_json='{"zh": "连接器凭证（迁移）", "en": "Connector credentials (migrated)"}',
                description_json="{}",
                kind="bearer_token",
                delivery="legacy_connector",
                fields_json="[]",
                target_policy_json="{}",
                consumer_types_json='["connector_instance"]',
                test_operation_json=None,
                rotation_policy_json=None,
                created_by=username,
            )
        credential = self._creds.create(
            template_id=template.template_id,
            owner_user_id=owner_user_id,
            display_name=f"connector:{instance_id}"[:200],
            scope_type="user",
            expires_at=None,
            created_by=username,
        )
        self._vault.put_version(credential.id, 1, dict(payload))
        self._bindings.create_or_replace(
            credential_db_id=credential.id,
            consumer_type="connector_instance",
            consumer_id=instance_id,
            agent_id=None,
            user_id=owner_user_id,
            requirement_id=None,
            requirement_digest="legacy",
            binding_alias=instance_id,
            created_by=username,
        )
        return str(credential.id)

    # ----------------------------------------------------------------- audit
    def credential_audit(self, *, limit: int = 100) -> list[dict[str, Any]]:
        rows = self._audit.query(action_prefix="credential.", limit=limit)
        return [
            {"ts": r.ts, "actor": r.actor, "action": r.action, "target": r.target} for r in rows
        ]
