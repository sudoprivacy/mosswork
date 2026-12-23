import asyncio
import hashlib
import json
import secrets
import time
from contextlib import nullcontext
from copy import copy
from types import SimpleNamespace

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI, Request

from octop import __version__
from octop.api.control import build_control_app
from octop.api.enterprise import build_web_app
from octop.api.middleware.runtime_activity import RuntimeActivityMiddleware
from octop.infra.db.repos.execution import ExecutionConflict
from octop.infra.errors import MossworkError
from octop.infra.execution.enrollment import issue_code, remove_worker, revoke_code
from octop.infra.execution.node_channel import NodeChannel
from octop.infra.execution.runtime_grants import GRANT_HEADER, verify_runtime_grant
from octop.infra.execution.service import ExecutionService, public_frames


@pytest.fixture
async def control(env):
    _, server, headers = env
    repo = server.services.execution_repo
    owner = server.services.user_repo.get_by_username("admin").id
    repo.configure_topology({"worker": "https://worker.test"})
    repo.enable_placements()
    server.services.agent_repo.create(agent_id="instance", user_id=owner, name="Expert")
    server.services.thread_repo.insert(
        thread_id="thread",
        agent_id="instance",
        user_id=owner,
        channel_type="dashboard",
        session_key="thread",
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=build_control_app(server)), base_url="http://control"
    ) as client:
        yield client, server, headers, owner


@pytest.fixture
def signing_key(tmp_path, monkeypatch):
    key = Ed25519PrivateKey.generate()
    private = tmp_path / "private.pem"
    private.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    public = tmp_path / "public.pem"
    public.write_bytes(
        key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    )
    monkeypatch.setenv("MOSSWORK_RUNTIME_GRANT_PRIVATE_KEY_FILE", str(private))
    monkeypatch.setenv("MOSSWORK_RUNTIME_GRANT_PUBLIC_KEY_FILE", str(public))
    return key


@pytest.fixture
async def dynamic_site(env, signing_key, tmp_path, monkeypatch):
    _, server, headers = env
    identity = tmp_path / "identity"
    identity.write_text("test-im-identity")
    monkeypatch.setenv("MOSSWORK_DYNAMIC_WORKERS", "1")
    monkeypatch.setenv("MOSSWORK_OFFLINE_SITE", "demo")
    monkeypatch.setenv("MOSSWORK_WORKER_JOIN_URL", "https://edge.demo")
    monkeypatch.setenv("MOSSWORK_IM_IDENTITY_KEY_FILE", str(identity))
    monkeypatch.setenv("MOSSWORK_IM_URL", "http://im:8090")
    monkeypatch.setenv("MOSSWORK_COMPANY_URL", "https://app.demo")
    monkeypatch.delenv("MOSSWORK_NODE_REGISTRY_FILE", raising=False)
    repo = server.services.execution_repo
    repo.initialize_dynamic_workers("demo")
    repo.enable_placements()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=build_control_app(server)), base_url="http://control"
    ) as client:
        yield client, server, headers, repo


def worker_join(name="worker-a", ip="10.0.1.29"):
    return {
        "site": "demo",
        "version": __version__,
        "node": name,
        "origin": f"http://{ip}:19186",
        "request_id": secrets.token_urlsafe(32),
        "token": secrets.token_urlsafe(32),
        "resources": {"sandbox_slots": 2, "tasks_per_sandbox": 1, "sandbox_memory": "256m"},
    }


async def test_dynamic_site_empty_web_and_join(dynamic_site):
    api, server, admin, repo = dynamic_site
    web = build_web_app(server, "", runtime_client=api, control_url="http://control")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=web), base_url="http://web"
    ) as client:
        assert (await client.get("/api/auth/me", headers=admin)).status_code == 200
        assert (await client.get("/api/admin/execution-nodes", headers=admin)).status_code == 200
        assert (
            await client.post("/api/agents", headers=admin, json={"name": "new"})
        ).status_code == 503
    assert repo.topology() == {}
    assert repo.worker_for(None) is None
    request = worker_join()
    issued = issue_code(repo)
    assert issued["url"] == "https://edge.demo"
    assert abs(issued["expires_at"] - time.time() - 1800) < 5
    auth = {"Authorization": "Bearer " + issued["code"]}
    path = "/_cluster/worker/join"
    first = await api.post(path, headers=auth, json=request)
    assert first.status_code == 200, first.text
    assert first.headers["cache-control"] == "no-store"
    assert set(first.json()) == {"site", "node", "identity", "public", "im_endpoint", "public_url"}
    assert first.json()["identity"] == "test-im-identity"
    assert first.json()["im_endpoint"] == "im:8090"
    assert (await api.post(path, headers=auth, json=request)).json() == first.json()
    assert (await api.post(path, headers=auth, json=worker_join())).status_code == 403
    assert repo.topology() == {"worker-a": request["origin"]}
    assert any(
        row["node_id"] == "worker-a"
        and row["state"] == "registered"
        and row["address"] == "10.0.1.29:19186"
        for row in repo.nodes(include_pending=True)
    )
    worker = {"Authorization": "Bearer " + request["token"]}
    registration = {
        "node": "worker-a",
        "incarnation": "boot",
        "container_id": "c1",
        "capacity": 2,
        "sandbox_slots": 2,
        "tasks_per_sandbox": 1,
    }
    assert (
        await api.post("/_cluster/worker/register", headers=auth, json=registration)
    ).status_code == 403
    assert (
        await api.post(
            "/_cluster/worker/register", headers=worker, json={**registration, "node": "worker-b"}
        )
    ).status_code == 403
    invalid = await api.post(
        "/_cluster/worker/register", headers=worker, json={**registration, "capacity": 1}
    )
    assert invalid.status_code == 409
    result = await api.post("/_cluster/worker/register", headers=worker, json=registration)
    assert result.status_code == 200, result.text
    assert not repo.node_ready("worker-a", "boot")
    assert repo.node_overview()[0]["cluster_running_limit"] == 0
    heartbeat = {"node": "worker-a", "incarnation": "boot"}
    result = await api.post("/_cluster/worker/heartbeat", headers=worker, json=heartbeat)
    assert result.status_code == 200, result.text
    assert repo.node_ready("worker-a", "boot")
    assert repo.route(None) == request["origin"]
    assert repo.node_overview()[0]["cluster_running_limit"] == 2
    code = issue_code(repo)["code"]
    second = worker_join("worker-b", "10.0.1.30")
    assert (
        await api.post(path, headers={"Authorization": "Bearer " + code}, json=second)
    ).status_code == 200
    repo.initialize_dynamic_workers("demo")
    assert len(repo.topology()) == 2
    assert repo.worker_for(None) == "worker-a"
    assert repo.node_overview()[0]["cluster_running_limit"] == 2
    other_auth = {"Authorization": "Bearer " + second["token"]}
    registration_b = {
        **registration,
        "node": "worker-b",
        "incarnation": "boot-b",
        "container_id": "c-b",
    }
    assert (
        await api.post("/_cluster/worker/register", headers=other_auth, json=registration_b)
    ).status_code == 200
    assert (
        await api.post("/_cluster/worker/heartbeat", headers=other_auth, json=registration_b)
    ).status_code == 200
    assert repo.node_overview()[0]["cluster_running_limit"] == 4
    assert repo.worker_for(None) == "worker-a"
    configure = {k: v for k, v in request.items() if k not in {"token", "request_id"}}
    configure["origin"] = "http://10.0.1.29:19187"
    configure["resources"] = {**configure["resources"], "sandbox_slots": 3}
    path = "/_cluster/worker/configure"
    assert (await api.post(path, headers=other_auth, json=configure)).status_code == 403
    assert (await api.post(path, headers=worker, json=configure)).status_code == 403
    repo.record_stop(
        "worker-a", "boot", {"container_id": "c1", "running": False, "finished_at": "verified"}
    )
    assert (await api.post(path, headers=worker, json=configure)).status_code == 200
    assert repo.topology()["worker-a"] == request["origin"]
    registration.update(incarnation="boot2", container_id="c2", capacity=3, sandbox_slots=3)
    assert (
        await api.post("/_cluster/worker/register", headers=worker, json=registration)
    ).status_code == 200
    heartbeat.update(incarnation="boot2")
    assert (
        await api.post("/_cluster/worker/heartbeat", headers=worker, json=heartbeat)
    ).status_code == 200
    assert repo.route(None) == configure["origin"]
    assert repo.node_overview()[0]["cluster_running_limit"] == 5


async def test_initial_worker_can_correct_configuration_without_binding_employees(dynamic_site):
    api, _, _, repo = dynamic_site
    request = worker_join()
    auth = {"Authorization": "Bearer " + issue_code(repo)["code"]}
    join = "/_cluster/worker/join"
    assert (await api.post(join, headers=auth, json=request)).status_code == 200
    assert repo.worker_for(None) is None
    request["origin"] = "http://10.0.1.29:19200"
    request["resources"]["sandbox_slots"] = 3
    assert (await api.post(join, headers=auth, json=request)).status_code == 200
    assert repo.topology()["worker-a"] == request["origin"]
    worker = {"Authorization": "Bearer " + request["token"]}
    updated = {k: v for k, v in request.items() if k not in {"token", "request_id"}}
    updated["origin"] = "http://10.0.1.29:19201"
    assert (
        await api.post("/_cluster/worker/configure", headers=worker, json=updated)
    ).status_code == 200
    assert repo.topology()["worker-a"] == updated["origin"]
    other = worker_join("worker-b", "10.0.1.30")
    second = {"Authorization": "Bearer " + issue_code(repo)["code"]}
    assert (await api.post(join, headers=second, json=other)).status_code == 200
    repo.register(
        "worker-b", "boot", "worker", capacity=2, sandbox_slots=2, container_id="c2", dynamic=True
    )
    assert repo.worker_for(None) is None
    repo.heartbeat("worker-b", "boot")
    assert repo.worker_for(None) == "worker-b"
    repo.register(
        "worker-a", "boot", "worker", capacity=3, sandbox_slots=3, container_id="c1", dynamic=True
    )
    repo.heartbeat("worker-a", "boot")
    assert repo.worker_for(None) == "worker-b"
    assert repo.route(None) == other["origin"]


async def test_dynamic_code_revocation_and_node_retirement(dynamic_site):
    api, _, _, repo = dynamic_site
    with pytest.raises(ExecutionConflict, match="dynamic_worker_enrollment_required"):
        repo.add_worker("orphan", "http://10.0.1.20:8088")
    with pytest.raises(ExecutionConflict, match="dynamic_worker_enrollment_required"):
        repo.sync_worker_resources(
            {"orphan": "http://10.0.1.20:8088"},
            {"orphan": {"sandbox_slots": 1, "tasks_per_sandbox": 1, "sandbox_memory": 2**26}},
            add_worker="orphan",
        )
    assert not repo.topology()
    revoked = issue_code(repo)["code"]
    revoke_code(repo, revoked)
    request = worker_join()
    path = "/_cluster/worker/join"
    assert (
        await api.post(path, headers={"Authorization": "Bearer " + revoked}, json=request)
    ).status_code == 403
    issued = issue_code(repo)["code"]
    auth = {"Authorization": "Bearer " + issued}
    assert (await api.post(path, headers=auth, json=request)).status_code == 200
    with pytest.raises(ExecutionConflict, match="invalid_worker_join_code"):
        revoke_code(repo, issued)
    repo.register(
        "worker-a", "boot", "worker", capacity=2, sandbox_slots=2, container_id="c1", dynamic=True
    )
    repo.heartbeat("worker-a", "boot")
    with pytest.raises(ExecutionConflict, match="stop_unconfirmed"):
        remove_worker(repo, "worker-a")
    repo.record_stop(
        "worker-a", "boot", {"container_id": "c1", "running": False, "finished_at": "verified"}
    )
    with repo.db.transaction() as conn:
        conn.execute("INSERT INTO execution_owners VALUES(1,'worker-a','boot',1)")
    with pytest.raises(ExecutionConflict, match="worker_still_in_use"):
        remove_worker(repo, "worker-a")
    assert repo.topology()["worker-a"] == request["origin"]
    with repo.db.transaction() as conn:
        conn.execute("DELETE FROM execution_owners WHERE node_id='worker-a'")
        conn.execute(
            "INSERT INTO execution_runs(run_id,user_id,agent_id,thread_id,operation,request_key,request_json,state,node_id,created_at,updated_at) VALUES('r',1,'a','t','chat','k','{}','unknown','worker-a',1,1)"
        )
    with pytest.raises(ExecutionConflict, match="worker_still_in_use"):
        remove_worker(repo, "worker-a")
    with repo.db.transaction() as conn:
        conn.execute("UPDATE execution_runs SET state='completed' WHERE run_id='r'")
    remove_worker(repo, "worker-a")
    assert repo.topology() == {} and repo.worker_for(None) is None
    assert repo.node("worker-a")["state"] == "stopped"
    repo.require_worker_stopped("worker-a")
    assert not repo.accepts_worker(
        "worker-a", hashlib.sha256(request["token"].encode()).hexdigest()
    )
    fresh = {"Authorization": "Bearer " + issue_code(repo)["code"]}
    assert (await api.post(path, headers=fresh, json=worker_join())).status_code == 403
    assert (await api.post(path, headers=fresh, json=worker_join("worker-b"))).status_code == 200


async def test_remove_keeps_legacy_multi_worker_employee_routing(dynamic_site):
    api, _, _, repo = dynamic_site
    for suffix, ip in [("a", "10.0.1.29"), ("b", "10.0.1.30")]:
        node = "worker-" + suffix
        auth = {"Authorization": "Bearer " + issue_code(repo)["code"]}
        result = await api.post("/_cluster/worker/join", headers=auth, json=worker_join(node, ip))
        assert result.status_code == 200
        repo.register(
            node, "boot", "worker", capacity=2, sandbox_slots=2, container_id=suffix, dynamic=True
        )
        repo.heartbeat(node, "boot")
    repo.record_stop(
        "worker-a", "boot", {"container_id": "a", "running": False, "finished_at": "verified"}
    )
    with repo.db.transaction() as conn:
        conn.execute(
            "UPDATE settings SET value=? WHERE key='execution.employee_nodes'",
            (json.dumps(["worker-a", "worker-b"]),),
        )
    before = repo.topology()
    with pytest.raises(ExecutionConflict, match="worker_shard_migration_required"):
        remove_worker(repo, "worker-a")
    assert repo.topology() == before
    assert repo.worker_for(None) == "worker-a"


async def test_enrollment_rejection_diagnostics_are_private(dynamic_site, monkeypatch, caplog):
    api, server, _, repo = dynamic_site
    path = "/_cluster/worker/join"
    issued = issue_code(repo)
    auth = {"Authorization": "Bearer " + issued["code"]}
    body = worker_join("private-node")
    assert (await api.post(path, json=body, headers=auth)).status_code == 200
    second = issue_code(repo)
    other_auth = {"Authorization": "Bearer " + second["code"]}
    caplog.clear()
    conflict = await api.post(path, json=body, headers=other_auth)
    monkeypatch.setattr(type(repo), "_now", lambda self, conn: second["expires_at"])
    expired = await api.post(path, json=worker_join("unregistered"), headers=other_auth)
    server.services.settings_repo.set("execution.upgrade_batch", "private-batch")
    upgrade = await api.post(path, json=body, headers=auth)
    for response in (conflict, expired, upgrade):
        assert response.status_code == 403
        assert response.json() == {"detail": "worker_enrollment_denied"}
    messages = [r.getMessage() for r in caplog.records if r.name == "octop.api.control"]
    assert messages == [
        f"Worker enrollment denied action=join reason={reason}"
        for reason in (
            "worker_identity_conflict",
            "worker_join_code_expired",
            "worker_upgrade_in_progress",
        )
    ]
    for secret in (
        issued["code"],
        second["code"],
        body["token"],
        body["request_id"],
        body["origin"],
        body["node"],
        "private-batch",
    ):
        assert secret not in caplog.text


@pytest.mark.parametrize(("error", "status"), [(ExecutionConflict, 403), (ValueError, 422)])
async def test_enrollment_diagnostics_never_echo_raw_exceptions(
    dynamic_site, monkeypatch, caplog, error, status
):
    api, _, _, _ = dynamic_site

    def reject(*args, **kwargs):
        raise error("unexpected-private-input: do-not-log")

    monkeypatch.setattr("octop.api.control.enroll", reject)
    body = worker_join()
    del body["token"], body["request_id"]
    result = await api.post("/_cluster/worker/configure", json=body)
    assert result.status_code == status
    if status == 403:
        assert "action=configure reason=other" in caplog.text
    assert "unexpected-private-input" not in result.text and "do-not-log" not in result.text
    assert "unexpected-private-input" not in caplog.text and "do-not-log" not in caplog.text


async def test_unknown_caller_cannot_distinguish_existing_and_new_worker(dynamic_site):
    api, _, _, repo = dynamic_site
    url = "/_cluster/worker/join"
    code = issue_code(repo)["code"]
    valid = {"Authorization": "Bearer " + code}
    assert (await api.post(url, json=worker_join(), headers=valid)).status_code == 200
    invalid = {"Authorization": "Bearer " + secrets.token_urlsafe(32)}
    known = await api.post(url, headers=invalid, json=worker_join())
    unknown = await api.post(url, headers=invalid, json=worker_join("other", "10.0.1.30"))
    assert known.status_code == unknown.status_code == 403
    assert known.json() == unknown.json()


async def test_prune_expired_codes_preserves_completed_join_retries(dynamic_site, monkeypatch):
    api, _, _, repo = dynamic_site
    request = worker_join()
    code = issue_code(repo)
    auth = {"Authorization": "Bearer " + code["code"]}
    path = "/_cluster/worker/join"
    assert (await api.post(path, headers=auth, json=request)).status_code == 200
    expired = issue_code(repo)
    monkeypatch.setattr(type(repo), "_now", lambda self, conn: expired["expires_at"])
    fresh = issue_code(repo)
    with repo.db.connect() as conn:
        codes = conn.execute(
            "SELECT key FROM settings WHERE key LIKE 'execution.join_code.%'"
        ).fetchall()
    assert [row[0] for row in codes] == [
        "execution.join_code." + hashlib.sha256(fresh["code"].encode()).hexdigest()
    ]
    assert (await api.post(path, headers=auth, json=request)).status_code == 200


async def test_dynamic_site_invalid_configuration_does_not_consume_code(dynamic_site):
    api, server, _, repo = dynamic_site
    code = issue_code(repo)["code"]
    request = worker_join()
    auth = {"Authorization": "Bearer " + code}
    path = "/_cluster/worker/join"
    for update in [
        {"origin": "http://127.0.0.1:80"},
        {"node": "control"},
        {"version": "0.0.0"},
        {"resources": {**request["resources"], "sandbox_slots": 0}},
    ]:
        response = await api.post(path, headers=auth, json={**request, **update})
        assert response.status_code in {403, 422}
        assert request["token"] not in response.text
        assert code not in response.text
        assert repo.topology() == {}
    server.services.settings_repo.set("execution.upgrade_batch", "upgrading")
    with pytest.raises(ExecutionConflict, match="worker_upgrade_in_progress"):
        issue_code(repo)
    assert (await api.post(path, headers=auth, json=request)).status_code == 403
    with repo.db.transaction() as conn:
        conn.execute("DELETE FROM settings WHERE key='execution.upgrade_batch'")
    assert (await api.post(path, headers=auth, json=request)).status_code == 200
    with repo.db.connect() as conn:
        values = conn.execute(
            "SELECT key,value FROM settings WHERE key LIKE 'execution.%'"
        ).fetchall()
    assert not any(code in key + value or request["token"] in key + value for key, value in values)


async def test_dynamic_site_code_single_use_and_expiry(dynamic_site, monkeypatch):
    api, _, _, repo = dynamic_site
    issued = issue_code(repo)
    auth = {"Authorization": "Bearer " + issued["code"]}
    path = "/_cluster/worker/join"
    wrong = {**worker_join(), "site": "other"}
    assert (await api.post(path, headers=auth, json=wrong)).status_code == 403
    results = await asyncio.gather(
        api.post(path, headers=auth, json=worker_join()),
        api.post(path, headers=auth, json=worker_join("worker-b", "10.0.1.30")),
    )
    assert sorted(result.status_code for result in results) == [200, 403]
    assert len(repo.topology()) == 1
    issued = issue_code(repo)
    monkeypatch.setattr(type(repo), "_now", lambda self, conn: issued["expires_at"])
    response = await api.post(
        path,
        headers={"Authorization": "Bearer " + issued["code"]},
        json=worker_join("worker-c", "10.0.1.31"),
    )
    assert response.status_code == 403
    assert len(repo.topology()) == 1


async def test_runtime_grant_admission_and_current_placement(control, signing_key, monkeypatch):
    client, server, headers, owner = control
    repo = server.services.execution_repo
    repo.register("worker", "boot", "worker")
    path = "/api/agents/instance/chat/ws"
    body = {"agent_id": "instance", "path": path, "method": "WEBSOCKET"}
    endpoint = "/_cluster/runtime-grant"
    assert (await client.post(endpoint, json=body)).status_code == 401
    for invalid in ("/api/agents/other/chat/ws", "/api/auth/login", path + "?token=leak"):
        assert (
            await client.post(endpoint, json={**body, "path": invalid}, headers=headers)
        ).status_code == 403
    response = await client.post(endpoint, json=body, headers=headers)
    assert response.status_code == 200, response.text
    grant = response.json()
    assert grant["origin"] == "https://worker.test"
    assert response.headers["cache-control"] == "no-store"
    expected = {
        "user": owner,
        "agent": "instance",
        "node": "worker",
        "incarnation": "boot",
        "path": path,
        "method": "WEBSOCKET",
    }
    await verify_runtime_grant(server, grant["token"], **expected)
    for field, value in {
        "user": owner + 1,
        "agent": "other",
        "node": "other",
        "incarnation": "old",
        "path": "/api/agents/instance/terminal/ws",
        "method": "POST",
    }.items():
        with pytest.raises(MossworkError):
            await verify_runtime_grant(server, grant["token"], **{**expected, field: value})
    claims = jwt.decode(
        grant["token"], signing_key.public_key(), algorithms=["EdDSA"], audience="mosswork-runtime"
    )
    now = int(time.time())
    await verify_runtime_grant(
        server,
        jwt.encode({**claims, "iat": now + 1, "exp": now + 31}, signing_key, algorithm="EdDSA"),
        **expected,
    )
    for changed in (
        {"iat": now + 5, "exp": now + 35},
        {"iat": now - 30, "exp": now},
        {"instance_id": claims["instance_id"] + 1},
        {"version": 2},
        {"iat": int(time.time()) - 50, "exp": int(time.time()) - 20},
        {"exp": int(time.time()) + 600},
        {"aud": "access"},
    ):
        with pytest.raises(MossworkError):
            await verify_runtime_grant(
                server,
                jwt.encode({**claims, **changed}, signing_key, algorithm="EdDSA"),
                **expected,
            )
    with pytest.raises(MossworkError):
        await verify_runtime_grant(
            server, jwt.encode(claims, Ed25519PrivateKey.generate(), algorithm="EdDSA"), **expected
        )
    with server.services.db.transaction() as connection:
        connection.execute(
            "UPDATE execution_placements SET version=version+1 WHERE agent_id=?", ("instance",)
        )
    with pytest.raises(MossworkError):
        await verify_runtime_grant(server, grant["token"], **expected)
    other = server.services.user_repo.create(username="other-owner", role="user")
    server.services.agent_repo.create(agent_id="theirs", user_id=other, name="Other")
    monkeypatch.setattr(
        repo, "runtime_grant", lambda *_: pytest.fail("cross-owner placement lookup")
    )
    assert (
        await client.post(
            endpoint,
            json={**body, "agent_id": "theirs", "path": "/api/agents/theirs/chat/ws"},
            headers=headers,
        )
    ).status_code == 404


@pytest.fixture
def node_token(monkeypatch, tmp_path):
    token = secrets.token_urlsafe(36)
    secret = tmp_path / "node-token"
    secret.write_text(token)
    registry = tmp_path / "registry.json"
    registry.write_text(json.dumps({"worker": hashlib.sha256(token.encode()).hexdigest()}))
    monkeypatch.setenv("MOSSWORK_NODE_TOKEN_FILE", str(secret))
    monkeypatch.setenv("MOSSWORK_NODE_REGISTRY_FILE", str(registry))
    return secret


async def test_node_channel_and_idempotent_task_receipts(control, monkeypatch, node_token):
    client, server, headers, owner = control
    repo = server.services.execution_repo
    pool_creations = []

    def pooled_client(**kwargs):
        pool_creations.append(kwargs)
        return client

    monkeypatch.setattr("octop.infra.execution.node_channel.httpx.AsyncClient", pooled_client)
    channel = NodeChannel("https://control", "worker", "boot")
    assert (
        await channel.request("register", container_id="container", capacity=3, sandbox_slots=2)
    )["ok"]
    await channel.request("heartbeat")
    body = {"agent_id": "instance", "thread_id": "thread", "request_id": "request", "text": "hello"}
    first, second = await asyncio.gather(
        *(client.post("/api/executions", headers=headers, json=body) for _ in range(2))
    )
    assert first.status_code == second.status_code == 202, first.text
    assert first.json() == second.json()
    receipt = first.json()
    assert receipt == {
        "run_id": receipt["run_id"],
        "request_id": "request",
        "agent_id": "instance",
        "thread_id": "thread",
        "state": "queued",
        "event_seq": 1,
    }
    assert first.headers["location"] == "/api/executions/" + receipt["run_id"]
    assert (
        await client.post("/api/executions", json={**body, "text": "changed"}, headers=headers)
    ).status_code == 409
    run = await channel.request("claim")
    fence = {"run_id": run["run_id"], "token": run["token"]}
    assert run["run_id"] == receipt["run_id"]
    assert await channel.request("claim") is None
    assert (await channel.request("check", **fence))["ok"]
    event = {
        "key": "batch",
        "payload": {"type": "execution.frames", "frames": [{"type": "token", "content": "ok"}]},
    }
    seq = await channel.request("event", **fence, **event)
    assert seq == await channel.request("event", **fence, **event)
    repo.command(run["run_id"], user=owner, key="stop", kind="cancel", payload={})
    assert (await channel.request("commands", **fence))[0]["command_key"] == "stop"
    assert (await channel.request("state", **fence))["state"] == "cancel_requested"
    await channel.request("applied", **fence, key="stop")
    committed = await channel.request("transition", **fence, state="cancelled")
    assert committed == await channel.request("transition", **fence, state="cancelled")
    with pytest.raises(ExecutionConflict, match="event_identity_conflict"):
        await channel.request(
            "transition", **fence, state="cancelled", final_frames=[{"type": "done"}]
        )
    replay = await client.post("/api/executions", json=body, headers=headers)
    assert replay.json()["state"] == "cancelled"
    assert replay.json()["event_seq"] > seq
    node_token.write_text(secrets.token_urlsafe(36))
    with pytest.raises(ExecutionConflict, match="executor_fenced"):
        await channel.request("heartbeat")
    assert len(pool_creations) == 1
    await channel.close()
    assert client.is_closed


async def test_remote_worker_command_failure_replays_through_control(
    control, monkeypatch, node_token
):
    client, server, headers, owner = control
    repo = server.services.execution_repo
    channel = NodeChannel("https://control", "worker", "boot")
    monkeypatch.setattr(channel, "_client", client)
    await channel.request("register", capacity=1, sandbox_slots=1, container_id="container")
    body = {
        "agent_id": "instance",
        "thread_id": "thread",
        "request_id": "remote-error",
        "text": "hi",
    }
    response = await client.post("/api/executions", headers=headers, json=body)
    assert response.status_code == 202, response.text
    run = await channel.request("claim", guarded_claim=True)

    async def handler(run, decision):
        await asyncio.Event().wait()
        yield {}

    async def fail_commands(active):
        raise TimeoutError("private command reader detail")

    service = ExecutionService(repo, node="worker", incarnation="boot", role="worker")
    service.node_channel = channel
    service.handler = handler
    monkeypatch.setattr(service, "_commands", fail_commands)
    monkeypatch.setattr(
        service.io, "run", lambda *_a, **_kw: pytest.fail("unexpected local DB access")
    )
    await asyncio.wait_for(service._execute(run), 5)
    event = repo.events(run["run_id"], user=owner)[-1]
    assert event["payload"]["state"] == "unknown"
    assert event["payload"]["failure"] == {
        "request_id": "remote-error",
        "reason": "stream_errors.service_timeout",
    }
    frames = public_frames(event, run=run["run_id"], thread="thread", locale="zh")
    error = next(frame for frame in frames if frame["type"] == "error")
    assert error["request_id"] == "remote-error"
    assert "private command reader detail" not in error["message"]


async def test_control_records_approval_and_inspects_unresolved_operations(control):
    client, server, headers, owner = control
    repo = server.services.execution_repo
    repo.register("worker", "boot", "worker", capacity=2, sandbox_slots=3)
    repo.submit(
        user=owner,
        agent="instance",
        thread="thread",
        operation="chat",
        key="approve-me",
        request={},
    )
    run = repo.claim("worker", "boot")
    repo.transition(
        run["run_id"],
        "worker",
        "boot",
        run["token"],
        "awaiting_approval",
        approval_id="approval-id",
    )
    path = "/api/executions/" + run["run_id"] + "/approval"
    body = {
        "request_id": "decision",
        "approval_id": "approval-id",
        "decisions": [{"type": "reject"}],
    }
    assert (await client.post(path, headers=headers, json=body)).status_code == 202
    assert (await client.post(path, headers=headers, json=body)).status_code == 202
    assert (
        await client.post(path, headers=headers, json={**body, "decisions": [{"type": "approve"}]})
    ).status_code == 409
    overview = (await client.get("/api/admin/execution-nodes", headers=headers)).json()["nodes"]
    assert next(node for node in overview if node["node_id"] == "worker")["workspace_count"] == 1
    review = "/api/admin/execution-nodes/worker/review"
    assert (await client.get(review, headers=headers)).json()["runs"][0]["run_id"] == run["run_id"]
    assert (await client.get(review + "/" + run["run_id"], headers=headers)).json()["run"][
        "state"
    ] == "awaiting_approval"


async def test_legacy_submission_receipt(control):
    client, server, headers, owner = control
    repo = server.services.execution_repo
    repo.register("worker", "boot", "worker")
    turn = {"thread_id": "thread", "messages": [{"role": "user", "content": "hello"}]}
    run = repo.submit(
        user=owner,
        agent="instance",
        thread="thread",
        operation="chat",
        key="old",
        request={"mode": "harness", "request": turn, "message_indices": []},
    )
    body = {"agent_id": "instance", "thread_id": "thread", "request_id": "old", "text": "hello"}
    response = await client.post("/api/executions", headers=headers, json=body)
    assert response.status_code == 202
    assert response.json()["run_id"] == run["run_id"]
    assert (
        await client.post("/api/executions", headers=headers, json={**body, "text": "different"})
    ).status_code == 409


async def test_web_control_worker_http_grant(control, signing_key):
    _, server, headers, _ = control
    repo = server.services.execution_repo
    repo.register("worker", "boot", "worker")
    shards = SimpleNamespace(
        node="worker",
        incarnation="boot",
        service=SimpleNamespace(node_channel=True),
        activity=lambda *_: nullcontext(),
    )
    worker_server = copy(server)
    worker_server.runtime_shards = shards
    worker = FastAPI()
    worker.add_middleware(RuntimeActivityMiddleware, server=worker_server)
    path = "/api/agents/instance/workspace/read"

    @worker.get(path)
    async def read(request: Request):
        assert request.headers[GRANT_HEADER] != "caller-provided"
        return {"accepted": True}

    worker_transport = httpx.ASGITransport(app=worker)
    mounts = {
        "https://worker.test": worker_transport,
        "https://control.test": httpx.ASGITransport(app=build_control_app(server)),
    }
    async with httpx.AsyncClient(mounts=mounts) as transport:
        web = build_web_app(
            server,
            "https://unused.test",
            runtime_client=transport,
            control_url="https://control.test",
        )
        supplied = {**headers, GRANT_HEADER: "caller-provided"}
        direct = await transport.get("https://worker.test" + path, headers=supplied)
        assert direct.status_code == 403
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=web), base_url="https://web.test"
        ) as edge:
            actual = await edge.get(path, headers=supplied)
            assert actual.status_code == 200, actual.text
            assert actual.json() == {"accepted": True}
            shards.incarnation = "replacement"
            stale = await edge.get(path, headers=headers)
            assert stale.status_code == 403
