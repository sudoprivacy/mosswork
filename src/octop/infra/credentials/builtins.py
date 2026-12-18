"""First installation of the two market skills' personal credential templates."""

from __future__ import annotations

from typing import TYPE_CHECKING

from octop.infra.credentials.fields import DEFAULT_FIELDS_BY_KIND
from octop.infra.credentials.models import (
    LocalizedText,
    TargetPolicy,
    TemplateCreateBody,
    TestOperation,
)
from octop.infra.errors import MossworkError

if TYPE_CHECKING:
    from octop.infra.credentials.service import CredentialService
    from octop.infra.db.repos.credentials import CredentialTemplateRow


def compatible_service(key: str, template: CredentialTemplateRow) -> bool:
    if key == "zentao-api":
        return (
            template.owner_type == "user"
            and template.kind == "http_basic"
            and template.delivery == "zentao_token"
        )
    if key == "shareone-api":
        policy = TargetPolicy.model_validate_json(template.target_policy_json)
        return (
            template.owner_type == "user"
            and template.kind == "api_key_header"
            and template.delivery == "brokered_http"
            and (policy.header_name or "X-API-Key").lower() == "x-api-key"
        )
    return True


def seed_templates(service: CredentialService) -> None:
    for zentao in (True, False):
        key = "zentao-api" if zentao else "shareone-api"
        delivery = "zentao_token" if zentao else "brokered_http"
        kind = "http_basic" if zentao else "api_key_header"
        if service.template_reserved(key, kind, delivery):
            continue
        fields = [f.model_copy(deep=True) for f in DEFAULT_FIELDS_BY_KIND[kind]]
        if zentao:
            fields[0].label = LocalizedText(zh="禅道地址", en="ZenTao URL")
            fields[1].label = LocalizedText(zh="禅道账号", en="ZenTao account")
            fields[2].label = LocalizedText(zh="禅道密码", en="ZenTao password")
        else:
            fields[0].label = LocalizedText(zh="ShareOne 地址", en="ShareOne URL")
            fields[0].default_value = "https://shareone.app"
        name = (
            LocalizedText(zh="禅道", en="ZenTao")
            if zentao
            else LocalizedText(zh="ShareOne", en="ShareOne")
        )
        body = TemplateCreateBody(
            template_id=key,
            owner_type="user",
            name=name,
            description=name,
            kind="http_basic" if zentao else "api_key_header",
            fields=fields,
            target_policy=TargetPolicy(
                allowed_methods=["GET", "POST", "PUT", "DELETE"],
                allowed_path_prefixes=["/api.php/v2"] if zentao else ["/api/v1"],
                header_name=None if zentao else "X-API-Key",
            ),
            test_operation=TestOperation(method="POST", path="/api.php/v2/users/login")
            if zentao
            else TestOperation(path="/api/v1/me"),
        )
        try:
            service.create_template(body, "system", delivery=delivery)
        except MossworkError:
            if not service.template_reserved(key, kind, delivery):
                raise
