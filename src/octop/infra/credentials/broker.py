"""CredentialBroker — the only runtime decryption and delivery path.

Every brokered call re-validates the binding, the credential and the template
policy before any network I/O, re-checks state across awaits (the
reviewed_mcp posture) and applies the auth material in memory only.
"""

from __future__ import annotations

import base64
import json
import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from typing import Any
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel

from octop.infra.credentials.dialog import CredentialDialog, credential_scope, valid_scope
from octop.infra.credentials.execution import cron_authorization, skill_call
from octop.infra.credentials.fields import auth_key, path_allowed, validate_test_operation
from octop.infra.credentials.models import TargetPolicy, TemplateField, TestOperation
from octop.infra.credentials.oauth2 import (
    OAuth2Flow,
    OAuth2StateStore,
    build_authorize_url,
    exchange_code,
)
from octop.infra.credentials.oauth2 import (
    refresh as oauth2_refresh,
)
from octop.infra.credentials.requirements import (
    parse_credential_requirements,
    runtime_bindings,
    skill_requirement_info,
)
from octop.infra.credentials.script_services import ScriptService
from octop.infra.credentials.service import checked_write
from octop.infra.credentials.ssrf_guard import (
    UnsafeBrokerUrlError,
    validate_brokered_url,
    validate_redirect,
)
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
)
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.utils.asyncio import offload
from octop.infra.utils.log_redaction import redact_diagnostic
from octop.infra.utils.ssrf_guard import UnsafeOutboundUrl, pinned_https_transport

logger = logging.getLogger(__name__)

MAX_RESPONSE_BYTES = 256 * 1024
MAX_REQUEST_BYTES = 64 * 1024
MAX_QUERY_PARAMS = 16
HTTP_TIMEOUT = 20
MAX_REDIRECTS = 3
ALLOWED_CONTENT_PREFIXES = ("application/json", "text/")
CC_TOKEN_SKEW_SECONDS = 60

SkillDigestProvider = Callable[[str, str, str | None], Awaitable[tuple[str | None, str]]]


class ScriptGrant(BaseModel):
    service: ScriptService
    binding_id: str


class ServiceReply(BaseModel):
    status: int
    text: str
    content_type: str = "text/plain"


class BrokerDenied(Exception):
    """Internal deny marker; carries the public reason only."""

    def __init__(self, code: ErrorCode, reason: str, *, issue: str | None = None) -> None:
        super().__init__(reason)
        self.code = code
        self.reason = reason
        self.issue = issue


class CredentialBroker:
    def __init__(
        self,
        *,
        template_repo: CredentialTemplateRepo,
        credential_repo: CredentialRepo,
        binding_repo: CredentialBindingRepo,
        vault: CredentialVault,
        audit: AuditRepo,
        skill_digest: SkillDigestProvider | None = None,
        skill_metadata: Callable[[str, str], Awaitable[Mapping[str, Any] | None]] | None = None,
        public_origin: str = "",
        dialog: CredentialDialog | None = None,
    ) -> None:
        self.dialog = dialog
        self._templates = template_repo
        self._creds = credential_repo
        self._bindings = binding_repo
        self._vault = vault
        self._audit = audit
        self._skill_digest = skill_digest
        self._skill_metadata = skill_metadata
        self._public_origin = public_origin.rstrip("/")
        self._cc_tokens: dict[tuple[int, int, str], tuple[str, float]] = {}
        self._oauth2_states = OAuth2StateStore()

    # ------------------------------------------------------------- helpers
    def _deny(
        self,
        code: ErrorCode,
        reason: str,
        *,
        issue: str | None = None,
        binding: CredentialBindingRow | None = None,
        method: str | None = None,
        path: str | None = None,
    ) -> BrokerDenied:
        payload: dict[str, Any] = {"reason": code.value}
        if cron := cron_authorization.get():
            cron.failure = code
            payload["cron_id"] = cron.cron_id
        if binding is not None:
            payload["binding_id"] = binding.binding_id
        if method:
            payload["method"] = method
        self._audit.system_event(
            "credential.broker.deny",
            target=binding.binding_id if binding else None,
            payload=json.dumps(payload, ensure_ascii=False),
        )
        return BrokerDenied(code, reason, issue=issue)

    def _allow(
        self,
        binding: CredentialBindingRow,
        credential: CredentialRow,
        method: str,
        path: str,
        status: int,
    ) -> None:
        self._audit.system_event(
            "credential.broker.allow",
            target=binding.binding_id,
            payload=json.dumps(
                {
                    "method": method,
                    **({"cron_id": cron.cron_id} if (cron := cron_authorization.get()) else {}),
                    "status": status,
                    "credential_id": credential.credential_id,
                    "credential_version": credential.current_version,
                },
                ensure_ascii=False,
            ),
        )

    def _load_template(self, template_id: str) -> CredentialTemplateRow:
        row = self._templates.get(template_id)
        if row is None:
            raise MossworkError(ErrorCode.CREDENTIAL_TEMPLATE_NOT_FOUND, "template missing")
        if row.status == "disabled":
            raise MossworkError.localized(
                ErrorCode.CREDENTIAL_TEMPLATE_INVALID,
                reason="disabled",
                details={"issue": "template_not_active"},
            )
        return row

    def _unchanged(self, template: CredentialTemplateRow) -> bool:
        current = self._templates.get(template.template_id)
        return (
            current is not None
            and replace(
                current,
                name_json=template.name_json,
                description_json=template.description_json,
                updated_at=template.updated_at,
                revision=template.revision,
            )
            == template
        )

    @staticmethod
    def _policy(template: CredentialTemplateRow) -> TargetPolicy:
        try:
            return TargetPolicy.model_validate_json(template.target_policy_json or "{}")
        except Exception:
            return TargetPolicy()

    @staticmethod
    def _check_alive(credential: CredentialRow) -> None:
        if credential.status != "active":
            raise BrokerDenied(ErrorCode.CREDENTIAL_REVOKED, "credential is not active")
        if credential.expires_at is not None and credential.expires_at <= now_ts():
            raise BrokerDenied(ErrorCode.CREDENTIAL_EXPIRED, "credential expired")

    def _resolve_payload(self, credential: CredentialRow) -> dict[str, Any]:
        version = self._creds.get_current_version(credential.id)
        if version is None:
            raise MossworkError(ErrorCode.CREDENTIAL_VAULT_UNAVAILABLE, "no secret version")
        return self._vault.resolve_for_broker(
            make_vault_ref(version.credential_version_id), credential.id
        )

    def _persist_payload(
        self, credential: CredentialRow, template: CredentialTemplateRow, payload: dict[str, Any]
    ) -> None:
        """Store a refreshed token payload as the next version (rotation-safe)."""
        new_version = credential.current_version + 1
        with checked_write():
            self._vault.put_version(credential.id, new_version, payload, advance=template)

    # ---------------------------------------------------------- entry point
    async def script_grants(self, agent_id: str, user_id: int, slug: str) -> list[ScriptGrant]:
        if self._skill_metadata is None:
            return []
        bindings = await runtime_bindings(
            self._bindings, self._templates, self._skill_metadata, agent_id, user_id, slug=slug
        )
        active = [
            b
            for b in bindings
            if b.user_id == user_id
            and b.status == "active"
            and b.requirement_id
            and valid_scope(b, credential_scope.get())
        ]
        meta = await self._skill_metadata(agent_id, slug)
        grants = []
        for req in parse_credential_requirements(meta):
            if req.service is None:
                continue
            _, digest, _ = await offload(skill_requirement_info, meta, self._templates, req.id)
            matching = [
                b for b in active if b.requirement_id == req.id and b.requirement_digest == digest
            ]
            matching = [b for b in matching if b.scope_key] or matching
            if len(matching) != 1:
                raise MossworkError.localized(ErrorCode.CREDENTIAL_BINDING_INVALID)
            grants.append(ScriptGrant(service=req.service, binding_id=matching[0].binding_id))
        return grants

    async def script_call(
        self,
        agent_id: str,
        user_id: int,
        slug: str,
        grant: ScriptGrant,
        *,
        method: str,
        path: str,
        query: dict[str, str] | None,
        body: dict[str, Any] | None,
    ) -> ServiceReply:
        # A handle is valid for this user, agent, skill, requirement and binding only.
        binding = await offload(self._bindings.get, grant.binding_id)
        if (
            not binding
            or self._skill_metadata is None
            or self._skill_digest is None
            or binding.consumer_type != "agent_skill"
            or binding.consumer_id != slug
            or binding.agent_id != agent_id
            or not valid_scope(binding, credential_scope.get())
            or binding.user_id != user_id
            or binding.status != "active"
            or binding.requirement_id != grant.service.id
        ):
            return ServiceReply(status=403, text="Service binding unavailable")
        try:
            return await self._execute_checked(
                agent_id=agent_id,
                user_id=user_id,
                binding_alias=binding.binding_alias,
                expected=grant,
                method=method,
                path=path,
                query=query,
                body=body,
            )
        except (BrokerDenied, MossworkError):
            return ServiceReply(status=403, text="Service request denied")

    async def execute(
        self,
        *,
        agent_id: str,
        user_id: int,
        binding_alias: str,
        skill: str | None = None,
        method: str,
        path: str,
        query: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
    ) -> str:
        """One brokered HTTP call; returns tool text (`Error: ...` on deny)."""
        try:
            reply = await self._execute_checked(
                agent_id=agent_id,
                user_id=user_id,
                binding_alias=binding_alias,
                skill=skill,
                method=method,
                path=path,
                query=query,
                body=body,
            )
            return reply.text
        except BrokerDenied as exc:
            if cron := cron_authorization.get():
                cron.failure = exc.code
            return f"Error: {exc.reason}"
        except MossworkError as exc:
            if cron := cron_authorization.get():
                cron.failure = exc.code
            return f"Error: {exc.message}"

    async def _execute_checked(
        self,
        *,
        agent_id: str,
        user_id: int,
        binding_alias: str,
        skill: str | None = None,
        method: str,
        path: str,
        query: dict[str, str] | None,
        body: dict[str, Any] | None,
        expected: ScriptGrant | None = None,
    ) -> ServiceReply:
        method = method.upper()
        cron = cron_authorization.get()
        grant = skill_call.get()
        if cron:
            await cron.check()
            if (user_id, agent_id) != (cron.user, cron.agent):
                raise self._deny(ErrorCode.CREDENTIAL_BROKER_DENIED, "task identity mismatch")
            rows = await runtime_bindings(
                self._bindings,
                self._templates,
                self._skill_metadata,
                agent_id,
                user_id,
                ids=cron.binding_ids,
            )
            if any(b.binding_id in cron.binding_ids and b.status == "needs_review" for b in rows):
                raise self._deny(
                    ErrorCode.CREDENTIAL_REQUIREMENT_CHANGED, "task binding requires review"
                )
            candidates = [
                b
                for b in rows
                if b.binding_id in cron.binding_ids
                and not b.scope_key
                and b.status == "active"
                and (b.binding_alias == binding_alias or b.requirement_id == binding_alias)
                and (
                    (b.consumer_type == "agent_skill" and (not skill or b.consumer_id == skill))
                    or (
                        b.consumer_type == "cron_job"
                        and b.consumer_id == cron.cron_id
                        and not skill
                    )
                )
                and (expected is None or b.binding_id == expected.binding_id)
            ]
        elif expected is not None:
            bound = await offload(self._bindings.get, expected.binding_id)
            candidates = (
                [bound]
                if (
                    bound
                    and bound.user_id == user_id
                    and bound.agent_id == agent_id
                    and bound.status == "active"
                    and bound.consumer_type == "agent_skill"
                    and bound.requirement_id == expected.service.id
                    and valid_scope(bound, credential_scope.get())
                )
                else []
            )
        elif (
            grant
            and (agent_id, user_id, skill, binding_alias, credential_scope.get())
            == (grant.agent, grant.user, grant.slug, grant.requirement, grant.scope)
            and grant.scope
        ):
            rows = await runtime_bindings(
                self._bindings,
                self._templates,
                self._skill_metadata,
                agent_id,
                user_id,
                slug=grant.slug,
            )
            matches = [
                b
                for b in rows
                if b.user_id == user_id
                and b.status == "active"
                and b.requirement_id == grant.requirement
                and b.requirement_digest == grant.digest
                and valid_scope(b, grant.scope)
            ]
            candidates = [b for b in matches if b.scope_key] or matches
        else:
            raise self._deny(
                ErrorCode.CREDENTIAL_BROKER_DENIED, "missing confirmed skill or task identity"
            )
        if not candidates:
            raise self._deny(
                ErrorCode.CREDENTIAL_BROKER_DENIED,
                "no active binding for this alias",
                method=method,
                path=path,
            )
        if len(candidates) > 1:
            raise self._deny(
                ErrorCode.CREDENTIAL_BROKER_DENIED,
                "binding alias is ambiguous",
                method=method,
                path=path,
            )
        binding = candidates[0]
        # 5. credential state (also re-checked in revalidate before send).
        credential = self._creds.get_by_db_id(binding.credential_id)
        if credential is None:
            raise self._deny(
                ErrorCode.CREDENTIAL_BROKER_DENIED, "credential missing", binding=binding
            )
        self._check_alive(credential)

        template = self._load_template(credential.template_id)
        policy = self._policy(template)

        # 4. digest re-check (skill: live frontmatter; cron: template snapshot).
        async def check_requirement() -> None:
            if binding.consumer_type == "agent_skill":
                if not self._skill_digest or not binding.requirement_id:
                    raise self._deny(
                        ErrorCode.CREDENTIAL_BINDING_INVALID,
                        "missing skill requirement",
                        binding=binding,
                    )
                try:
                    ref, digest = await self._skill_digest(
                        agent_id, binding.consumer_id, binding.requirement_id
                    )
                except MossworkError:
                    ref, digest = None, ""
                matches = ref == credential.template_id and (
                    not expected or ref == expected.service.template_ref
                )
            else:
                matches = binding.consumer_type == "cron_job"
                digest = self._policy_digest_of(template)
            if not matches or digest != binding.requirement_digest:
                changed = await offload(
                    self._bindings.mark_needs_review_if_unchanged,
                    binding.binding_id,
                    binding.requirement_digest,
                )
                if changed:
                    self._audit.system_event(
                        "credential.binding.needs_review", target=binding.binding_id, payload="{}"
                    )
                raise self._deny(
                    ErrorCode.CREDENTIAL_REQUIREMENT_CHANGED,
                    "credential requirements changed",
                    binding=binding,
                )

        await check_requirement()
        if credential.scope_type == "user" and credential.owner_user_id != user_id:
            raise self._deny(
                ErrorCode.CREDENTIAL_BINDING_INVALID, "credential owner mismatch", binding=binding
            )
        if self.dialog and credential.scope_type != "user":
            dept = await self.dialog.service.department_id_of(user_id)
            await offload(
                self.dialog.service.get_credential_row, user_id, credential.credential_id, dept
            )
        # 6. method / path / query policy.
        if method not in policy.allowed_methods:
            raise self._deny(
                ErrorCode.CREDENTIAL_TARGET_DENIED,
                f"method {method} not allowed",
                binding=binding,
                method=method,
                path=path,
            )
        if not path_allowed(path, policy):
            raise self._deny(
                ErrorCode.CREDENTIAL_TARGET_DENIED,
                "path outside allowed prefixes",
                binding=binding,
                method=method,
                path=path,
            )
        query = query or {}
        if len(query) > MAX_QUERY_PARAMS:
            raise self._deny(
                ErrorCode.CREDENTIAL_TARGET_DENIED,
                f"more than {MAX_QUERY_PARAMS} query parameters",
                binding=binding,
            )

        # 7. URL + SSRF (DNS on every hop; no implicit redirects).
        try:
            url = await offload(
                validate_brokered_url,
                policy.base_url,
                path or "",
                network_scope=policy.network_scope,
            )
        except UnsafeBrokerUrlError as exc:
            raise self._deny(
                ErrorCode.CREDENTIAL_TARGET_DENIED,
                str(exc),
                binding=binding,
                method=method,
                path=path,
            ) from None

        # 8. resolve the secret only after all policy checks passed.
        payload = self._resolve_payload(credential)

        # Request body limits.
        json_body: str | None = None
        if body is not None:
            json_body = json.dumps(body, ensure_ascii=False)
            if len(json_body.encode("utf-8")) > MAX_REQUEST_BYTES:
                raise self._deny(
                    ErrorCode.CREDENTIAL_TARGET_DENIED,
                    "request body too large",
                    binding=binding,
                )

        # revalidate closure: state must still hold right before we hit the wire.
        async def revalidate() -> None:
            if cron:
                await cron.check()
            await check_requirement()
            if self.dialog and credential.scope_type == "department":
                dept = await self.dialog.service.department_id_of(user_id)
                await offload(
                    self.dialog.service.get_credential_row, user_id, credential.credential_id, dept
                )
            fresh = self._creds.get_by_db_id(binding.credential_id)
            if fresh is None:
                raise BrokerDenied(ErrorCode.CREDENTIAL_REVOKED, "credential disappeared")
            self._check_alive(fresh)
            fresh_binding = self._bindings.get(binding.binding_id)
            if (
                not valid_scope(binding, credential_scope.get())
                or fresh_binding != binding
                or not self._unchanged(template)
                or fresh.current_version != credential.current_version
                and template.kind != "oauth2"
            ):
                raise BrokerDenied(ErrorCode.CREDENTIAL_REVOKED, "binding revoked")

        # 9. apply auth material (in memory only).
        try:
            headers = await self._auth_headers(template, policy, credential, payload)
        except BrokerDenied:
            raise
        except Exception as exc:
            raise self._deny(
                ErrorCode.CREDENTIAL_BROKER_DENIED,
                f"authentication step failed: {type(exc).__name__}",
                binding=binding,
            ) from None

        # 10. send with explicit redirect hops.
        try:
            transport = (
                await pinned_https_transport(url)
                if policy.network_scope == "public_https"
                else None
            )
        except UnsafeOutboundUrl:
            raise self._deny(
                ErrorCode.CREDENTIAL_TARGET_DENIED, "unsafe service address", binding=binding
            ) from None
        async with httpx.AsyncClient(
            transport=transport, trust_env=False, follow_redirects=False, timeout=HTTP_TIMEOUT
        ) as client:
            for hop in range(MAX_REDIRECTS + 1):
                await revalidate()
                try:
                    async with client.stream(
                        method,
                        url,
                        params=query or None,
                        content=json_body.encode() if json_body is not None else None,
                        headers={"content-type": "application/json", **headers}
                        if json_body is not None
                        else headers,
                    ) as response:
                        if response.is_redirect:
                            target = validate_redirect(
                                response.headers.get("location", ""),
                                url,
                                network_scope=policy.network_scope,
                            )
                            target_path = urlsplit(target).path if target else ""
                            if (
                                not target
                                or hop >= MAX_REDIRECTS
                                or not any(
                                    target_path == prefix
                                    or target_path.startswith(prefix.rstrip("/") + "/")
                                    for prefix in policy.allowed_path_prefixes
                                )
                            ):
                                raise self._deny(
                                    ErrorCode.CREDENTIAL_TARGET_DENIED,
                                    "redirect refused",
                                    binding=binding,
                                )
                            url = target
                            query = {}
                            continue
                        self._allow(binding, credential, method, path, response.status_code)
                        content_type = (
                            response.headers.get("content-type", "").split(";")[0].strip().lower()
                        )
                        if content_type and not content_type.startswith(ALLOWED_CONTENT_PREFIXES):
                            return ServiceReply(status=502, text="Error: unsupported content-type")
                        data = bytearray()
                        async for chunk in response.aiter_bytes(chunk_size=16384):
                            if len(data) + len(chunk) > MAX_RESPONSE_BYTES:
                                return ServiceReply(
                                    status=502, text="Error: service response too large"
                                )
                            data.extend(chunk)
                        text = data.decode("utf-8", errors="replace")
                        for secret in (*headers.values(), *payload.values()):
                            if isinstance(secret, str) and secret:
                                text = text.replace(secret, "[redacted]")
                        return ServiceReply(
                            status=response.status_code,
                            text=redact_diagnostic(text),
                            content_type=content_type or "text/plain",
                        )
                except httpx.HTTPError as exc:
                    outcome = f"network error ({type(exc).__name__}); " + (
                        "the request may have reached the server — do not retry"
                        if method not in ("GET", "HEAD")
                        else "retry may be safe"
                    )
                    return ServiceReply(status=502, text=f"Error: {outcome}")
        raise self._deny(ErrorCode.CREDENTIAL_TARGET_DENIED, "redirect refused", binding=binding)

    # ------------------------------------------------------- auth materials
    @staticmethod
    def _policy_digest_of(template: CredentialTemplateRow) -> str:
        from octop.infra.credentials.policy_digest import policy_digest

        return policy_digest(template.kind, CredentialBroker._policy(template))

    @staticmethod
    def _template_auth_fields(template: CredentialTemplateRow) -> list[TemplateField]:
        """Parse ``fields_json`` leniently — corrupt rows behave as no fields."""
        try:
            return [
                TemplateField.model_validate(item)
                for item in json.loads(template.fields_json or "[]")
            ]
        except Exception:
            return []

    def _auth_value(
        self, template: CredentialTemplateRow, payload: dict[str, Any], role: str
    ) -> str:
        """Auth material by ``auth_role`` (falls back to legacy key == role)."""
        fields = self._template_auth_fields(template)
        key = auth_key(fields, role)
        if key is None:
            raise self._deny(
                ErrorCode.CREDENTIAL_BROKER_DENIED,
                f"凭证模板缺少 {role} 认证用途字段，无法生成认证信息",
                issue="missing_auth_role",
            )
        value = payload.get(key)
        if value is None or not str(value).strip():
            raise self._deny(
                ErrorCode.CREDENTIAL_BROKER_DENIED,
                f"凭证字段 {key} 未配置值，无法生成认证信息",
                issue="missing_auth_value",
            )
        return str(value)

    async def _auth_headers(
        self,
        template: CredentialTemplateRow,
        policy: TargetPolicy,
        credential: CredentialRow,
        payload: dict[str, Any],
    ) -> dict[str, str]:
        kind = template.kind
        if kind == "http_basic":
            raw = f"{self._auth_value(template, payload, 'username')}:{self._auth_value(template, payload, 'password')}"
            token = base64.b64encode(raw.encode("utf-8")).decode("ascii")
            return {"Authorization": f"Basic {token}"}
        if kind == "api_key_header":
            name = policy.header_name or "X-API-Key"
            return {name: self._auth_value(template, payload, "api_key")}
        if kind == "bearer_token":
            return {"Authorization": f"Bearer {self._auth_value(template, payload, 'token')}"}
        if kind == "oauth2":
            access, refreshed = await self._oauth2_access(template, policy, credential, payload)
            if refreshed is not None:
                payload = refreshed
            return {"Authorization": f"Bearer {access}"}
        if kind == "client_credentials":
            access = await self._client_credentials_token(template, policy, credential, payload)
            return {"Authorization": f"Bearer {access}"}
        raise self._deny(
            ErrorCode.CREDENTIAL_BROKER_DENIED,
            f"unsupported kind {kind}",
        )

    def _token_failure(self, exc: httpx.HTTPError | ValueError) -> BrokerDenied:
        if isinstance(exc, httpx.RequestError):
            return self._deny(
                ErrorCode.CREDENTIAL_BROKER_DENIED, "token request failed", issue="token_network"
            )
        if isinstance(exc, httpx.HTTPStatusError):
            return self._deny(
                ErrorCode.CREDENTIAL_BROKER_DENIED, "token request rejected", issue="token_rejected"
            )
        return self._deny(
            ErrorCode.CREDENTIAL_BROKER_DENIED, "invalid token response", issue="token_response"
        )

    async def _oauth2_access(
        self,
        template: CredentialTemplateRow,
        policy: TargetPolicy,
        credential: CredentialRow,
        payload: dict[str, Any],
    ) -> tuple[str, dict[str, Any] | None]:
        """Return (access_token, refreshed_payload_or_None)."""
        access = payload.get("access_token")
        expires_at = payload.get("expires_at") or payload.get("token_expires_at")
        if not access:
            raise self._deny(
                ErrorCode.CREDENTIAL_BROKER_DENIED,
                "oauth2 credential is not authorized yet",
                issue="oauth2_unauthorized",
            )
        still_valid = True
        if isinstance(expires_at, (int, float)):
            still_valid = expires_at > time.time() + CC_TOKEN_SKEW_SECONDS
        elif isinstance(payload.get("expires_in"), (int, float)):
            acquired_at = payload.get("acquired_at")
            if isinstance(acquired_at, (int, float)):
                still_valid = (
                    acquired_at + float(payload["expires_in"]) - CC_TOKEN_SKEW_SECONDS > time.time()
                )
        if still_valid:
            return str(access), None
        refresh_token = payload.get("refresh_token")
        if not refresh_token:
            raise self._deny(
                ErrorCode.CREDENTIAL_EXPIRED,
                "oauth2 token expired; re-authorize the credential",
            )
        flow = self._oauth2_flow(template, policy, payload)
        try:
            tokens = await oauth2_refresh(flow, str(refresh_token))
        except (httpx.HTTPError, ValueError) as exc:
            raise self._token_failure(exc) from None
        merged = dict(payload)
        merged.update(tokens)
        merged["acquired_at"] = time.time()
        if not self._unchanged(template):
            raise MossworkError.localized(ErrorCode.CREDENTIAL_BROKER_DENIED)
        self._persist_payload(credential, template, merged)
        self._audit.system_event("credential.oauth2.refresh", target=credential.credential_id)
        return str(tokens["access_token"]), merged

    def _oauth2_flow(
        self,
        template: CredentialTemplateRow,
        policy: TargetPolicy,
        payload: dict[str, Any],
    ) -> OAuth2Flow:
        return OAuth2Flow(
            authorization_url=policy.authorization_url or "",
            token_url=policy.token_url or "",
            client_id=self._auth_value(template, payload, "client_id"),
            client_secret=self._auth_value(template, payload, "client_secret"),
            redirect_uri=f"{self._public_origin}/api/credentials/oauth2/callback",
        )

    async def _client_credentials_token(
        self,
        template: CredentialTemplateRow,
        policy: TargetPolicy,
        credential: CredentialRow,
        payload: dict[str, Any],
    ) -> str:
        key = (credential.id, credential.current_version, policy.token_url or "")
        cached = self._cc_tokens.get(key)
        if cached and cached[1] > time.time():
            return cached[0]
        flow_data = {
            "grant_type": "client_credentials",
            "client_id": self._auth_value(template, payload, "client_id"),
            "client_secret": self._auth_value(template, payload, "client_secret"),
        }
        try:
            async with httpx.AsyncClient(
                trust_env=False, follow_redirects=False, timeout=HTTP_TIMEOUT
            ) as client:
                response = await client.post(policy.token_url or "", data=flow_data)
                response.raise_for_status()
                tokens = response.json()
                if not isinstance(tokens, dict) or not tokens.get("access_token"):
                    raise ValueError("token endpoint returned no access_token")
        except (httpx.HTTPError, ValueError) as exc:
            raise self._token_failure(exc) from None
        access = tokens["access_token"]
        expires_in = tokens.get("expires_in")
        ttl = (
            max(0.0, float(expires_in) - CC_TOKEN_SKEW_SECONDS)
            if isinstance(expires_in, (int, float))
            else 300.0
        )
        self._cc_tokens[key] = (str(access), time.time() + ttl)
        return str(access)

    # ------------------------------------------------------------- testing
    async def execute_test(
        self,
        *,
        credential: CredentialRow,
        username: str,
        field_values: dict[str, str] | None = None,
    ) -> tuple[int, str]:
        """Run the template's test_operation through the same guarded path."""
        template = await offload(self._load_template, credential.template_id)
        policy = self._policy(template)
        if not template.test_operation_json:
            raise MossworkError(
                ErrorCode.CREDENTIAL_TEMPLATE_INVALID,
                "template defines no test operation",
                details={"issue": "test_operation_missing"},
            )
        operation = TestOperation.model_validate_json(template.test_operation_json)
        validate_test_operation(policy, operation)
        try:
            self._check_alive(credential)
            url = await offload(
                validate_brokered_url,
                policy.base_url,
                operation.path,
                network_scope=policy.network_scope,
            )
            payload: dict[str, Any] = (
                dict(field_values)
                if field_values
                else await offload(self._resolve_payload, credential)
            )
            headers = await self._auth_headers(template, policy, credential, payload)
            async with httpx.AsyncClient(
                trust_env=False, follow_redirects=False, timeout=HTTP_TIMEOUT
            ) as client:
                if not self._unchanged(template):
                    raise BrokerDenied(ErrorCode.CREDENTIAL_BROKER_DENIED, "template changed")
                response = await client.request(operation.method, url, headers=headers)
        except BrokerDenied as exc:
            if exc.issue == "token_network":
                raise MossworkError.localized(ErrorCode.CREDENTIAL_TEST_REQUEST_FAILED) from None
            if exc.code == ErrorCode.CREDENTIAL_BROKER_DENIED:
                raise MossworkError(
                    exc.code,
                    exc.reason,
                    details={"issue": exc.issue or "test_auth", "reason": "authentication failed"},
                ) from None
            raise MossworkError.localized(exc.code) from None
        except UnsafeBrokerUrlError:
            raise MossworkError.localized(ErrorCode.CREDENTIAL_TARGET_DENIED) from None
        except httpx.HTTPError:
            raise MossworkError.localized(ErrorCode.CREDENTIAL_TEST_REQUEST_FAILED) from None
        await offload(
            self._audit.user_event,
            username,
            "credential.test",
            target=credential.credential_id,
            payload=json.dumps({"status": response.status_code}),
        )
        text = response.content[:MAX_RESPONSE_BYTES].decode("utf-8", errors="replace")
        return response.status_code, redact_diagnostic(text)

    # ----------------------------------------------------------- connector
    def resolve_connector_secret(self, credential_db_id: int) -> dict[str, Any]:
        """E pathway: state checks + vault resolve (no HTTP policy; sync)."""
        credential = self._creds.get_by_db_id(credential_db_id)
        if credential is None:
            raise MossworkError(ErrorCode.CREDENTIAL_NOT_FOUND, "credential missing")
        self._check_alive(credential)
        return self._resolve_payload(credential)

    # --------------------------------------------------------------- oauth2
    async def build_authorization_url(
        self, credential: CredentialRow, user_id: int, username: str
    ) -> str:
        template = self._load_template(credential.template_id)
        policy = self._policy(template)
        payload = self._resolve_payload(credential)
        state = self._oauth2_states.issue(credential.id, user_id)
        flow = self._oauth2_flow(template, policy, payload)
        self._audit.user_event(
            username, "credential.oauth2.authorize", target=credential.credential_id
        )
        return build_authorize_url(flow, state)

    def consume_oauth2_state(self, state: str) -> tuple[int, int] | None:
        """One-shot state → (credential_db_id, user_id); caller checks the user."""
        return self._oauth2_states.consume(state)

    async def complete_authorization(
        self,
        credential: CredentialRow,
        *,
        code: str,
    ) -> None:
        template = self._load_template(credential.template_id)
        policy = self._policy(template)
        payload = self._resolve_payload(credential)
        flow = self._oauth2_flow(template, policy, payload)
        try:
            tokens = await exchange_code(flow, code)
        except Exception as exc:
            self._audit.system_event(
                "credential.oauth2.callback",
                target=credential.credential_id,
                payload=json.dumps({"result": "error", "cause": type(exc).__name__}),
            )
            raise MossworkError(
                ErrorCode.CREDENTIAL_BROKER_DENIED,
                f"oauth2 code exchange failed: {type(exc).__name__}",
            ) from None
        merged = dict(payload)
        merged.update(tokens)
        merged["acquired_at"] = time.time()
        self._persist_payload(credential, template, merged)
        self._audit.system_event(
            "credential.oauth2.callback",
            target=credential.credential_id,
            payload=json.dumps({"result": "ok", "version": credential.current_version + 1}),
        )
