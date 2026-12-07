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
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from octop.infra.credentials.models import TargetPolicy, TemplateField
from octop.infra.credentials.oauth2 import (
    OAuth2Flow,
    OAuth2StateStore,
    build_authorize_url,
    exchange_code,
)
from octop.infra.credentials.oauth2 import (
    refresh as oauth2_refresh,
)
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
from octop.infra.utils.log_redaction import redact_diagnostic

logger = logging.getLogger(__name__)

MAX_RESPONSE_BYTES = 256 * 1024
MAX_REQUEST_BYTES = 64 * 1024
MAX_QUERY_PARAMS = 16
HTTP_TIMEOUT = 20
MAX_REDIRECTS = 3
ALLOWED_CONTENT_PREFIXES = ("application/json", "text/")
CC_TOKEN_SKEW_SECONDS = 60

SkillDigestProvider = Callable[[str, str, str | None], Awaitable[tuple[str | None, str]]]


class BrokerDenied(Exception):
    """Internal deny marker; carries the public reason only."""

    def __init__(self, code: ErrorCode, reason: str) -> None:
        super().__init__(reason)
        self.code = code
        self.reason = reason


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
        public_origin: str = "",
    ) -> None:
        self._templates = template_repo
        self._creds = credential_repo
        self._bindings = binding_repo
        self._vault = vault
        self._audit = audit
        self._skill_digest = skill_digest
        self._public_origin = public_origin.rstrip("/")
        self._cc_tokens: dict[tuple[int, int, str], tuple[str, float]] = {}
        self._oauth2_states = OAuth2StateStore()

    # ------------------------------------------------------------- helpers
    def _deny(
        self,
        code: ErrorCode,
        reason: str,
        *,
        binding: CredentialBindingRow | None = None,
        method: str | None = None,
        path: str | None = None,
    ) -> BrokerDenied:
        payload: dict[str, Any] = {"reason": code.value}
        if binding is not None:
            payload["binding_id"] = binding.binding_id
        if method:
            payload["method"] = method
        if path:
            payload["path"] = path
        self._audit.system_event(
            "credential.broker.deny",
            target=binding.binding_id if binding else None,
            payload=json.dumps(payload, ensure_ascii=False),
        )
        return BrokerDenied(code, reason)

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
                    "path": path,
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
        return row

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

    def _persist_payload(self, credential: CredentialRow, payload: dict[str, Any]) -> None:
        """Store a refreshed token payload as the next version (rotation-safe)."""
        new_version = credential.current_version + 1
        self._vault.put_version(credential.id, new_version, payload)
        self._creds.set_current_version(credential.id, new_version)

    # ---------------------------------------------------------- entry point
    async def execute(
        self,
        *,
        agent_id: str,
        user_id: int,
        binding_alias: str,
        method: str,
        path: str,
        query: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
    ) -> str:
        """One brokered HTTP call; returns tool text (`Error: ...` on deny)."""
        try:
            status, text = await self._execute_checked(
                agent_id=agent_id,
                user_id=user_id,
                binding_alias=binding_alias,
                method=method,
                path=path,
                query=query,
                body=body,
            )
            return text
        except BrokerDenied as exc:
            return f"Error: {exc.reason}"
        except MossworkError as exc:
            return f"Error: {exc.message}"

    async def _execute_checked(
        self,
        *,
        agent_id: str,
        user_id: int,
        binding_alias: str,
        method: str,
        path: str,
        query: dict[str, str] | None,
        body: dict[str, Any] | None,
    ) -> tuple[int, str]:
        method = method.upper()
        # 2. locate by (alias, agent) from trusted state; ambiguity → deny.
        candidates = self._bindings.find_active_by_alias(binding_alias, agent_id)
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
        # 3. consumer consistency: binding.agent_id already pinned by the query;
        #    the write path guarantees cron bindings belong to their creator.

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
        if binding.consumer_type == "agent_skill" and self._skill_digest is not None:
            _ref, digest = await self._skill_digest(
                agent_id, binding.consumer_id, binding.requirement_id
            )
            if digest != binding.requirement_digest:
                raise self._deny(
                    ErrorCode.CREDENTIAL_REQUIREMENT_CHANGED,
                    "skill credential requirements changed; re-confirm the binding",
                    binding=binding,
                )
        elif binding.consumer_type == "cron_job":
            current = self._policy_digest_of(template)
            if current != binding.requirement_digest:
                raise self._deny(
                    ErrorCode.CREDENTIAL_REQUIREMENT_CHANGED,
                    "template policy changed; re-confirm the binding",
                    binding=binding,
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
        if not any((path or "").startswith(prefix) for prefix in policy.allowed_path_prefixes):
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
            url = validate_brokered_url(
                policy.base_url, path or "", network_scope=policy.network_scope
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
        def revalidate() -> None:
            fresh = self._creds.get_by_db_id(binding.credential_id)
            if fresh is None:
                raise BrokerDenied(ErrorCode.CREDENTIAL_REVOKED, "credential disappeared")
            self._check_alive(fresh)
            fresh_binding = self._bindings.get(binding.binding_id)
            if fresh_binding is None or fresh_binding.status != "active":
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
        revalidate()
        async with httpx.AsyncClient(
            trust_env=False, follow_redirects=False, timeout=HTTP_TIMEOUT
        ) as client:
            hops = 0
            while True:
                try:
                    response = await client.request(
                        method,
                        url,
                        params=query or None,
                        content=json_body.encode("utf-8") if json_body else None,
                        headers={"content-type": "application/json", **headers}
                        if json_body
                        else headers,
                    )
                except httpx.HTTPError as exc:
                    outcome = f"network error ({type(exc).__name__}); " + (
                        "the request may have reached the server — do not retry"
                        if method not in ("GET", "HEAD")
                        else "retry may be safe"
                    )
                    return 0, f"Error: {outcome}"
                if response.is_redirect:
                    hops += 1
                    location = response.headers.get("location", "")
                    target = validate_redirect(location, url, network_scope=policy.network_scope)
                    if target is None or hops > MAX_REDIRECTS:
                        raise self._deny(  # noqa: TRY301
                            ErrorCode.CREDENTIAL_TARGET_DENIED,
                            "redirect refused",
                            binding=binding,
                        )
                    url = target
                    revalidate()
                    continue
                break

        self._allow(binding, credential, method, path, response.status_code)

        # 11. response shaping.
        content_type = (response.headers.get("content-type") or "").split(";")[0].strip().lower()
        if content_type and not content_type.startswith(ALLOWED_CONTENT_PREFIXES):
            return response.status_code, "Error: unsupported content-type"
        data = response.content[:MAX_RESPONSE_BYTES]
        text = data.decode("utf-8", errors="replace")
        if len(response.content) > MAX_RESPONSE_BYTES:
            text += "\n[truncated]"
        return response.status_code, redact_diagnostic(text)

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
        key: str | None = next((f.key for f in fields if f.auth_role == role), None)
        if key is None and any(f.key == role for f in fields):
            key = role  # templates created before auth_role existed
        if key is None:
            raise self._deny(
                ErrorCode.CREDENTIAL_BROKER_DENIED,
                f"凭证模板缺少 {role} 认证用途字段，无法生成认证信息",
            )
        value = payload.get(key)
        if value is None or not str(value).strip():
            raise self._deny(
                ErrorCode.CREDENTIAL_BROKER_DENIED,
                f"凭证字段 {key} 未配置值，无法生成认证信息",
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
        except Exception as exc:
            raise self._deny(
                ErrorCode.CREDENTIAL_BROKER_DENIED,
                f"oauth2 refresh failed: {type(exc).__name__}",
            ) from None
        merged = dict(payload)
        merged.update(tokens)
        merged["acquired_at"] = time.time()
        self._persist_payload(credential, merged)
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
        except Exception as exc:
            raise self._deny(
                ErrorCode.CREDENTIAL_BROKER_DENIED,
                f"client_credentials token fetch failed: {type(exc).__name__}",
            ) from None
        access = tokens.get("access_token")
        if not access:
            raise self._deny(
                ErrorCode.CREDENTIAL_BROKER_DENIED,
                "token endpoint returned no access_token",
            )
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
        template = self._load_template(credential.template_id)
        policy = self._policy(template)
        if not template.test_operation_json:
            raise MossworkError(
                ErrorCode.CREDENTIAL_TEMPLATE_INVALID, "template defines no test operation"
            )
        test_op = json.loads(template.test_operation_json)
        if field_values:
            payload: dict[str, Any] = dict(field_values)
        else:
            payload = self._resolve_payload(credential)
        try:
            headers = await self._auth_headers(template, policy, credential, payload)
        except BrokerDenied as exc:
            return 0, f"Error: {exc.reason}"
        try:
            url = validate_brokered_url(
                policy.base_url,
                test_op.get("path", "/"),
                network_scope=policy.network_scope,
            )
        except UnsafeBrokerUrlError as exc:
            return 0, f"Error: {exc}"
        self._check_alive(credential)
        async with httpx.AsyncClient(
            trust_env=False, follow_redirects=False, timeout=HTTP_TIMEOUT
        ) as client:
            response = await client.request(test_op.get("method", "GET"), url, headers=headers)
        self._audit.user_event(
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
        self._persist_payload(credential, merged)
        self._audit.system_event(
            "credential.oauth2.callback",
            target=credential.credential_id,
            payload=json.dumps({"result": "ok", "version": credential.current_version + 1}),
        )
