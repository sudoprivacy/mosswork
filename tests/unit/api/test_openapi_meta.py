"""Unit tests for OpenAPI schema customization."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient
from tests.support.app import ensure_control_plane_bound, write_mosswork_config

from octop.api.app import build_app
from octop.infra.server import MossworkServer


async def test_openapi_has_bearer_security_and_descriptions(tmp_mosswork_home: Path) -> None:
    write_mosswork_config(tmp_mosswork_home, enable_api_docs=True)
    srv = MossworkServer(home=tmp_mosswork_home)
    await srv.start()
    await ensure_control_plane_bound(srv)
    try:
        app = build_app(srv)
        with TestClient(app) as c:
            assert c.get("/api/docs").status_code == 200
            spec = c.get("/api/openapi.json").json()
        for suffix, method in (
            ("/tools/{tool_name}/authorization", "get"),
            ("/skill-document", "get"),
            ("/skill-services/{slug}", "get"),
            ("/skill-services/{slug}", "post"),
        ):
            operation = next(
                methods[method] for path, methods in spec["paths"].items() if path.endswith(suffix)
            )
            assert (
                operation["summary"]
                and operation["responses"]["200"]["content"]["application/json"]["schema"]
            )
        assert spec["info"]["description"]
        assert "BearerAuth" in spec["components"]["securitySchemes"]
        login = spec["paths"]["/api/auth/login"]["post"]
        assert login["summary"] == "Sign in"
        me = spec["paths"]["/api/auth/me"]["get"]
        assert "BearerAuth" in me["security"][0]
        assert "security" not in spec["paths"]["/api/setup/status"]["get"]
        messaging = spec["paths"]["/api/im/conversations/{id}/messages"]["post"]
        assert messaging["summary"] == "Send a text or image message"
        assert (
            "client_message_id"
            in messaging["requestBody"]["content"]["application/json"]["schema"]["properties"]
        )
        assert spec["paths"]["/api/im/media/{id}"]["get"]["summary"]
        preview = spec["paths"]["/api/skill-packages/market/{version_id}/preview"]["post"]
        assert preview["summary"]
        assert preview["description"]
        schema = spec["components"]["schemas"]["SkillInstallPreview"]
        assert schema["properties"]["source"]["$ref"].endswith("/SkillInstallationSource")
        assert schema["properties"]["changes"]["items"]["$ref"].endswith("/SkillChange")

    finally:
        await srv.stop()
