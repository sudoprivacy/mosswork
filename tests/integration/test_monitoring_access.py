"""Exercise monitoring with the product's administrator and employee sessions."""

import json

import httpx

from octop.api.routers import monitoring
from octop.infra.execution import local_resource_monitor, resource_series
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


async def test_resource_reads_are_available_without_prometheus_and_require_monitoring_access(
    env, monkeypatch
):
    client, _, admin = env
    monkeypatch.delenv("MOSSWORK_RESOURCE_PROMETHEUS_URL", raising=False)
    capacity = "/api/monitoring/capacity"
    timeseries = "/api/monitoring/timeseries"
    assert (await client.get(capacity)).status_code == 401
    user = await client.post(
        "/api/users", headers=admin, json={"username": "observer", "password": TEST_PASSWORD}
    )
    assert user.status_code == 201
    headers = await auth_header(client, username="observer")
    assert (await client.get(capacity, headers=headers)).status_code == 403
    assert (await client.get(timeseries, headers=headers)).status_code == 403
    updated = await client.patch(
        f"/api/users/{user.json()['id']}", headers=admin, json={"permissions": ["monitoring_view"]}
    )
    assert updated.status_code == 200
    snapshot = await client.get(capacity, headers=headers)
    assert snapshot.status_code == 200
    assert snapshot.headers["cache-control"] == "no-store"
    assert snapshot.json()["tracking_state"] == "untracked"
    assert snapshot.json()["shared_budget"] is None
    series = await client.get(timeseries, headers=headers)
    assert series.status_code == 200
    assert series.json()["state"] == "unconfigured"
    assert (await client.get(f"{timeseries}?node_id=unknown", headers=headers)).status_code == 404
    assert (await client.get(f"{timeseries}?window=5d", headers=headers)).status_code == 422
    updated = await client.patch(
        f"/api/users/{user.json()['id']}", headers=admin, json={"permissions": []}
    )
    assert updated.status_code == 200
    assert (await client.get(capacity, headers=headers)).status_code == 403


async def test_only_admin_sees_slot_occupants(env_with_main_agent):
    client, server, admin, agent_id = env_with_main_agent
    await client.post(
        "/api/users",
        headers=admin,
        json={
            "username": "observer",
            "password": TEST_PASSWORD,
            "permissions": ["monitoring_view"],
        },
    )
    observer = await auth_header(client, username="observer")
    repo = server.services.execution_repo
    memory = 256 * 1024**2
    repo.configure_sandbox_budget(total=2 * memory, sandbox=memory)
    server.services.settings_repo.set("execution.mode", "distributed-v1")
    repo.register("worker", "boot", "worker")
    assert repo.reserve_sandbox("worker", "boot", agent_id, "sandbox", memory)
    path = "/api/monitoring/capacity"
    public = (await client.get(path, headers=observer)).json()
    assert public["nodes"][0]["occupants"] is None
    assert public["nodes"][0]["reserved_slots"] == 1
    private = (await client.get(path, headers=admin)).json()
    (entry,) = private["nodes"][0]["occupants"]
    assert entry["agent_id"] == agent_id
    assert entry["memory_bytes"] == memory
    assert entry["name"]
    schema = client._mosswork_app.openapi()
    assert "administrators" in schema["paths"][path]["get"]["description"]


async def test_scrape_requires_the_independent_token_and_exports_bounded_labels(
    tmp_mosswork_home, monkeypatch
):
    path = "/_cluster/resource-metrics"
    monkeypatch.delenv("MOSSWORK_MONITORING_TOKEN_FILE", raising=False)
    async with mosswork_client(tmp_mosswork_home) as (client, _):
        assert (await client.get(path)).status_code == 404
    token = tmp_mosswork_home / "scrape.token"
    token.write_text("test-scrape-only\n")
    config = tmp_mosswork_home / "config.json"
    previous = json.loads(config.read_text())
    previous["monitoring"] = {"scrape_token_file": str(token)}
    config.write_text(json.dumps(previous))
    async with mosswork_client(tmp_mosswork_home) as (client, _):
        assert (await client.get(path)).status_code == 401
        response = await client.get(path, headers={"Authorization": "Bearer test-scrape-only"})
        assert response.status_code == 200
        assert 'mosswork_runtime_info{node_id="local"} 1.0' in response.text
        assert 'reason="node_slots_full"' in response.text


async def test_native_desktop_timeseries_uses_host_metrics_without_prometheus(env, monkeypatch):
    client, _, admin = env
    monkeypatch.setenv("MOSSWORK_DESKTOP", "1")
    monkeypatch.delenv("MOSSWORK_RESOURCE_PROMETHEUS_URL", raising=False)
    monkeypatch.delenv("MOSSWORK_AGENT_ISOLATION", raising=False)
    now = 1_800_000_009
    monkeypatch.setattr(local_resource_monitor, "time", lambda: now)
    path = "/api/monitoring/timeseries"
    response = await client.get(path, headers=admin)
    assert response.status_code == 200
    data = response.json()
    assert data["state"] == "available"
    assert data["source"] == "local"
    assert set(data["series"]) == {"host_cpu", "host_memory", "host_disk"}
    for series in data["series"].values():
        assert series["state"] == "fresh"
        assert series["sampled_at"] == now
        assert series["points"][0][0] == data["end"]

    now += 30
    response = await client.get(f"{path}?window=6h", headers=admin)
    assert response.status_code == 200
    data = response.json()
    assert len(data["series"]["host_cpu"]["points"]) == 1
    assert data["series"]["host_cpu"]["sampled_at"] == now

    monkeypatch.setenv("MOSSWORK_AGENT_ISOLATION", "docker")
    response = await client.get(path, headers=admin)
    assert response.json()["state"] == "unconfigured"


async def test_resource_series_distinguishes_stale_zero_and_missing_samples(monkeypatch):
    now = 1_800_000_000
    monkeypatch.setattr(resource_series, "time", lambda: now)

    def prometheus(request: httpx.Request) -> httpx.Response:
        query = request.url.params["query"]
        assert request.url.path == "/api/v1/query_range"
        assert request.url.params["lookback_delta"] == "30s"
        if 'timestamp(up{job="node-exporter"}' in query:
            values = [[now - 45, str(now - 52)]]
        elif "node_memory_MemAvailable_bytes" in query:
            values = [[now - 45, "1024"]]
        elif "timestamp(mosswork_runtime_info" in query:
            values = [[now, str(now - 5)]]
        elif "mosswork_running_sandboxes" in query and "container_" not in query:
            values = [[now, "0"]]
        else:
            values = []
        return httpx.Response(
            200, json={"status": "success", "data": {"result": [{"values": values}]}}
        )

    async_client = httpx.AsyncClient
    monkeypatch.setattr(
        resource_series.httpx,
        "AsyncClient",
        lambda **kwargs: async_client(transport=httpx.MockTransport(prometheus), **kwargs),
    )
    result = await resource_series.resource_series("http://prometheus", "worker", "1h", "/")
    assert result.series["host_memory"].state == "stale"
    assert result.series["host_memory"].sampled_at == now - 52
    assert result.series["running_sandboxes"].state == "fresh"
    assert result.series["running_sandboxes"].points == [(now, 0)]
    assert result.series["sandbox_memory"].state == "missing"
