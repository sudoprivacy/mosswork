"""Skill credential declarations must be unambiguous before authorization."""

import pytest

from octop.infra.credentials.requirements import (
    parse_credential_requirements,
    skill_requirement_info,
)
from octop.infra.errors import MossworkError


@pytest.mark.parametrize(
    "extra",
    [
        {"required": "false"},
        {"required": 1},
        {"template_ref": 123},
        {"url": "https://example.com"},
        {"headers": {}},
        {"id": True},
    ],
)
def test_invalid_requirement(extra):
    req = {"id": "account", "template_ref": "orders", **extra}
    with pytest.raises(MossworkError):
        parse_credential_requirements({"mosswork": {"credential_requirements": [req]}})


def test_duplicate_requirement():
    req = {"id": "account", "template_ref": "orders"}
    with pytest.raises(MossworkError):
        parse_credential_requirements({"mosswork": {"credential_requirements": [req, req]}})


@pytest.mark.asyncio
async def test_queued_authorization_is_limited_to_the_original_task():
    from types import SimpleNamespace

    from octop.infra.credentials.execution import CronAuthorization

    job = SimpleNamespace(user_id=1, agent_id="expert", credential_binding_ids=["before"])
    auth = CronAuthorization("job", "expert", 1, ("before",), SimpleNamespace(get=lambda _: job))
    await auth.check()
    job.credential_binding_ids.append("after")
    await auth.check()
    assert auth.binding_ids == ("before",)
    job.credential_binding_ids.remove("before")
    with pytest.raises(MossworkError):
        await auth.check()


def test_missing_requirement_id():
    from unittest.mock import Mock

    with pytest.raises(MossworkError):
        skill_requirement_info({}, Mock(**{"list.return_value": []}), None)
