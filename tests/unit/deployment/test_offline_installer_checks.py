import hashlib
import importlib
import json
import socket
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest

OFFLINE = Path(__file__).resolve().parents[3] / "docker/enterprise/offline"
NODE = "worker-a"
BOOT = "a" * 32
GENERATION = BOOT + ":" + hashlib.sha256(b"started").hexdigest()[:16] + ":process"
COMPOSE = ("moss-office", "/etc/mosswork/compose.json")


@pytest.fixture
def helpers(monkeypatch):
    monkeypatch.syspath_prepend(str(OFFLINE))
    return importlib.import_module("checks"), importlib.import_module("manage")


def registered(state="ready"):
    return {
        "role": "worker",
        "incarnation": GENERATION,
        "state": state,
        "container_id": "old",
        "leased": True,
        "quarantined": False,
        "evidence": None,
    }


def container(running):
    return {
        "Id": "old",
        "Config": {"Labels": {"org.mosswork.incarnation": BOOT}},
        "State": {
            "Running": running,
            "StartedAt": "started",
            "FinishedAt": "finished",
            "Health": {"Status": "healthy"},
        },
    }


def test_first_install_live_rerun_and_proven_recovery(helpers):
    checks, _ = helpers
    plan = checks.worker_plan
    assert plan(NODE, BOOT, None, None, COMPOSE) == "create"
    assert plan(NODE, BOOT, registered(), container(True), COMPOSE) == "running"
    old = registered("stopped")
    old["evidence"] = json.dumps(
        {
            "source": "docker.inspect",
            "container_id": "old",
            "running": False,
            "finished_at": "finished",
        }
    )
    action, new = plan(NODE, BOOT, old, container(False), COMPOSE).split()
    assert action == "replace" and len(new) == 32 and new != BOOT
    assert plan(NODE, new, old, None, COMPOSE) == f"replace {new}"
    with pytest.raises(ValueError, match="original container is missing"):
        plan(NODE, BOOT, old, None, COMPOSE)
    changed = container(False)
    changed["State"]["FinishedAt"] = "later"
    with pytest.raises(ValueError, match="differs"):
        plan(NODE, BOOT, old, changed, COMPOSE)


@pytest.mark.parametrize(
    "state,running,missing",
    [
        ("ready", False, False),
        ("suspect", False, True),
        ("stopped", False, False),
        ("draining", True, False),
        ("suspect", True, False),
    ],
)
def test_recovery_names_original_generation(helpers, state, running, missing):
    checks, _ = helpers
    with pytest.raises(ValueError) as error:
        checks.worker_plan(
            NODE, BOOT, registered(state), None if missing else container(running), COMPOSE
        )
    assert "recovery_required" in str(error.value)
    assert f"confirm-stop --node {NODE} --incarnation {GENERATION}" in str(error.value)
    assert "unknown" in str(error.value)


def test_port_collision_and_published_port_ownership(helpers):
    checks, _ = helpers
    host = "127.0.0.1"
    with socket.socket() as listener:
        listener.bind((host, 0))
        listener.listen()
        port = listener.getsockname()[1]
        bindings = [(NODE, host, port)]
        with pytest.raises(ValueError, match="cannot bind"):
            checks.check_ports(bindings, COMPOSE[0], [], {}, [])
        row = ["-", f"0100007F:{port:04X}", "-", "0A", "-", "-", "-", "-", "-", "456"]
        owned = [("cid", COMPOSE[0], NODE, "False", "host", "null")]
        checks.check_ports(bindings, COMPOSE[0], owned, {"cid": {"456"}}, [row])
        with pytest.raises(ValueError, match="cannot bind"):
            checks.check_ports(bindings, COMPOSE[0], owned, {"cid": {"789"}}, [row])
    checks.check_ports(bindings, COMPOSE[0], [], {}, [])
    ports = json.dumps({"8088/tcp": [{"HostIp": host, "HostPort": str(port)}]})
    checks.check_ports(
        bindings, COMPOSE[0], [("cid", COMPOSE[0], NODE, "False", "net", ports)], {}, []
    )
    with pytest.raises(ValueError, match="published by"):
        checks.check_ports(
            bindings, COMPOSE[0], [("cid", "other", NODE, "False", "net", ports)], {}, []
        )


def test_pgdata_and_worker_volume_protection(helpers, tmp_path, monkeypatch):
    _, manage = helpers
    site = tmp_path / "site"
    site.mkdir()
    monkeypatch.setattr(manage, "STATE", site)
    root = tmp_path / "data"
    root.mkdir()
    identity = b"fingerprint"
    (root / ".moss-site").write_bytes(identity)
    pg = root / "pg/data"
    (pg / "global").mkdir(parents=True)
    (pg / "PG_VERSION").write_text("17")
    control = pg / "global/pg_control"
    control.write_bytes(b"12345678")
    app = root / NODE / "app"
    app.mkdir(parents=True)
    stamp = app / ".moss-volume"
    stamp.write_bytes(identity + NODE.encode())
    (app.parent / "incarnation").write_text(BOOT)
    roles = ["pg", NODE]
    (site / "storage.json").write_text(json.dumps({"pg": manage.pg_identity(pg), NODE: True}))

    def verify():
        return manage.storage(root, roles, roles, [], identity, False)

    verify()
    control.write_bytes(b"87654321")
    with pytest.raises(ValueError, match="PGDATA"):
        verify()
    control.write_bytes(b"12345678")
    stamp.unlink()
    with pytest.raises(ValueError, match="volume missing"):
        verify()
    stamp.write_bytes(identity + NODE.encode())
    (app.parent / "incarnation").unlink()
    with pytest.raises(ValueError, match="incarnation"):
        verify()


@pytest.mark.parametrize(
    "role,control_status", [("web", 200), (NODE, 422), (NODE, 403), (NODE, 302)]
)
def test_role_connections(helpers, tmp_path, monkeypatch, role, control_status):
    checks, _ = helpers
    token = tmp_path / "token"
    token.write_text("sample-per-node-token")
    for key, value in {
        "DATABASE_URL": "postgresql://user:private@10.0.0.1:5432/app",
        "IM_URL": "http://10.0.0.2:8090",
        "CONTROL_URL": "http://control.test:8091",
        "TRUSTED_HTTP_ORIGIN": "http://control.test:8091",
        "CONTROL_HTTP_IP": "10.0.0.3",
        "NODE_TOKEN_FILE": str(token),
    }.items():
        monkeypatch.setenv("MOSSWORK_" + key, value)
    monkeypatch.setattr(checks, "database", MagicMock())
    seen = []

    def reply(req):
        seen.append(req)
        if req.method == "POST":
            assert req.url.host == "10.0.0.3" and req.headers["host"] == "control.test:8091"
            assert req.headers["authorization"] == "Bearer " + token.read_text()
            assert json.loads(req.content) == {"node": NODE, "incarnation": "offline-check"}
            return httpx.Response(control_status, json={"detail": "Unprocessable Entity"})
        assert "authorization" not in req.headers
        return httpx.Response(200)

    real = httpx.Client

    def client(**kwargs):
        assert kwargs["trust_env"] is False and kwargs["follow_redirects"] is False
        return real(transport=httpx.MockTransport(reply), **kwargs)

    monkeypatch.setattr(httpx, "Client", client)
    workers = {"worker-a": "http://10.0.0.4:18088", "worker-b": "http://10.0.0.5:28088"}
    if control_status in (403, 302):
        with pytest.raises(SystemExit, match="CONTROL_URL"):
            checks.connections(role, workers)
    else:
        checks.connections(role, workers)
    if role == "web":
        assert [str(r.url) for r in seen] == [
            "http://10.0.0.2:8090/healthz",
            "http://control.test:8091/api/health/ready",
            "http://10.0.0.4:18088/api/health/ready",
            "http://10.0.0.5:28088/api/health/ready",
        ]
    else:
        assert [r.url.path for r in seen] == ["/healthz", "/_cluster/worker/check"]
