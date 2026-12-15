import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import HTTPException

from octop.api.enterprise_console.oauth import Authorization, callback_url, validate
from octop.config import enterprise_origin
from octop.infra.db.repos.resource_market import ResourceMarketRepo
from octop.infra.skills.enterprise_catalog import market_page


@pytest.mark.parametrize(
    ("company", "lan", "origin", "port", "expected"),
    [
        ("https://host.test:8443/", "", "", "8780", "https://host.test:8780"),
        ("https://new.test", "", "", "443", "https://new.test"),
        ("https://new.test", "", "https://console.test/", "18780", "https://console.test"),
        ("", "192.168.1.2", "", "8781", "http://192.168.1.2:8781"),
        ("", "", "", "8780", "http://localhost:8780"),
    ],
)
def test_console_and_server_agree(monkeypatch, company, lan, origin, port, expected):
    monkeypatch.delenv("MOSSWORK_ENTERPRISE_CALLBACK", raising=False)
    monkeypatch.setenv("MOSSWORK_COMPANY_URL", company)
    monkeypatch.setenv("MOSSWORK_ENTERPRISE_LAN_HOST", lan)
    monkeypatch.setenv("MOSSWORK_ENTERPRISE_PUBLIC_PORT", port)
    monkeypatch.setenv("MOSSWORK_ENTERPRISE_ORIGIN", origin)
    login = company or f"http://{lan or 'localhost'}:8088"
    assert enterprise_origin(origin, login, port, lan) == expected
    assert callback_url() == expected + "/auth/callback"
    request = Authorization(
        client_id="moss-enterprise",
        response_type="code",
        scope="mosswork.identity",
        redirect_uri=callback_url(),
        state="a" * 32,
        code_challenge="b" * 43,
        code_challenge_method="S256",
    )
    validate(request)
    request.redirect_uri = "https://other.test/auth/callback"
    with pytest.raises(HTTPException) as rejected:
        validate(request)
    assert rejected.value.status_code == 400


def test_market_page_and_search():
    rows = [
        {
            "manifest_json": json.dumps({"name": f"Item {i}", "description": "", "slug": str(i)}),
            "version_id": str(i),
            "version": "1",
        }
        for i in range(253)
    ]
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE market_resources (resource_id, kind, listed, recommended_version_id, name, description, slug)"
    )
    conn.execute(
        "CREATE TABLE market_versions (resource_id, version_id, version, manifest_json, published_at)"
    )
    for i, row in enumerate(rows):
        conn.execute(
            "INSERT INTO market_resources VALUES (?, 'skill', 1, ?, ?, '', ?)",
            (i, str(i), f"Item {i}", f"item_{i}"),
        )
        conn.execute(
            "INSERT INTO market_versions VALUES (?, ?, '1', ?, ?)",
            (i, str(i), row["manifest_json"], -i),
        )
    repo = ResourceMarketRepo(SimpleNamespace(connect=lambda: conn))
    catalog = Mock(wraps=repo.catalog)
    server = SimpleNamespace(
        services=SimpleNamespace(resource_market_repo=SimpleNamespace(catalog=catalog))
    )
    user = SimpleNamespace(is_admin=True)
    first = market_page(server, user, "skill", 0, "")
    catalog.assert_called_once_with("skill", offset=0, limit=19, query="")
    assert len(first["items"]) == 18 and first["more"]
    assert market_page(server, user, "skill", 18, "")["items"][0]["ref"] == "market-skill/18"
    last = market_page(server, user, "skill", 252, "")
    assert len(last["items"]) == 1 and not last["more"]
    catalog.reset_mock()
    assert market_page(server, user, "skill", 0, "ITEM 252") == last
    catalog.assert_called_once_with("skill", offset=0, limit=19, query="ITEM 252")
    assert market_page(server, user, "skill", 0, "%")["items"] == []
    conn.close()
