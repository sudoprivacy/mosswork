"""Exercise monitoring with the product's administrator and employee sessions."""

import httpx

from octop.api.routers import monitoring
from tests.support.app import mosswork_client
from tests.support.auth import TEST_PASSWORD, auth_header, bootstrap_admin


async def test_grant_opens_the_native_page_and_revocation_closes_existing_sessions(
    tmp_mosswork_home, monkeypatch
):
    monkeypatch.setenv("MOSSWORK_MONITORING_PROMETHEUS_URL", "http://127.0.0.1:19090")
    requests = []

    def prometheus(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, text="native Prometheus", headers={"content-type": "text/html"})

    async with mosswork_client(tmp_mosswork_home) as (client, _):
        await bootstrap_admin(client, tmp_mosswork_home)
        admin = await auth_header(client)
        employee = await client.post(
            "/api/users", headers=admin, json={"username": "viewer", "password": TEST_PASSWORD}
        )
        assert employee.status_code == 201, employee.text
        employee_path = f"/api/users/{employee.json()['id']}"
        viewer = await auth_header(client, username="viewer")
        assert (await client.post("/api/monitoring/session", headers=viewer)).status_code == 403
        query = "/monitoring/api/v1/query?query=up"
        assert (await client.get(query)).status_code == 401
        assert "Sign in to Mosswork" in (await client.get("/monitoring/query")).text
        grant = await client.patch(
            employee_path, headers=admin, json={"permissions": ["monitoring_view"]}
        )
        assert grant.status_code == 200, grant.text
        session = await client.post("/api/monitoring/session", headers=viewer)
        assert session.status_code == 204, session.text
        assert "HttpOnly" in session.headers["set-cookie"]
        assert "Secure" in session.headers["set-cookie"]
        assert "Path=/monitoring" in session.headers["set-cookie"]
        cookie = session.cookies["mosswork_monitoring"]
        headers = {"Cookie": f"mosswork_monitoring={cookie}"}

        async_client = httpx.AsyncClient
        monkeypatch.setattr(
            monitoring.httpx,
            "AsyncClient",
            lambda **kwargs: async_client(transport=httpx.MockTransport(prometheus), **kwargs),
        )
        assert (await client.get("/monitoring/query", headers=headers)).text == "native Prometheus"
        assert (await client.get(query, headers=headers)).status_code == 200
        assert requests[-1].url.path == "/api/v1/query"
        assert requests[-1].url.params["query"] == "up"
        assert "cookie" not in requests[-1].headers
        assert "authorization" not in requests[-1].headers
        assert (
            await client.get("/api/auth/me", headers={"Authorization": f"Bearer {cookie}"})
        ).status_code == 401
        assert (await client.post("/monitoring/-/reload", headers=headers)).status_code == 404
        assert (
            await client.patch(employee_path, headers=admin, json={"permissions": []})
        ).status_code == 200
        assert (await client.get(query, headers=headers)).status_code == 403
        assert len(requests) == 2


async def test_only_administrators_can_assign_or_remove_monitoring_view(env):
    client, _, admin = env
    manager = await client.post(
        "/api/users",
        headers=admin,
        json={
            "username": "manager",
            "password": TEST_PASSWORD,
            "permissions": ["users", "monitoring_view"],
        },
    )
    assert manager.status_code == 201, manager.text
    employee = await client.post(
        "/api/users", headers=admin, json={"username": "employee", "password": TEST_PASSWORD}
    )
    assert employee.status_code == 201, employee.text
    path = f"/api/users/{employee.json()['id']}"
    delegated = await auth_header(client, username="manager")
    grant = {"permissions": ["monitoring_view"]}
    assert (await client.patch(path, headers=delegated, json=grant)).status_code == 403
    assert (await client.patch(path, headers=admin, json=grant)).status_code == 200
    assert (
        await client.patch(path, headers=delegated, json={"permissions": []})
    ).status_code == 403
