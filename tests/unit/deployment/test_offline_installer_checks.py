import hashlib
import importlib
import json
import os
import socket
import sys
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest
import yaml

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


def test_first_boot_retry_requires_stopped_matching_container(helpers):
    checks, _ = helpers
    local = container(False)
    local["State"]["Status"] = "exited"
    assert checks.worker_plan(NODE, BOOT, None, local, COMPOSE, first_boot=True) == "create"
    for boot, running, first in [(BOOT, False, False), (BOOT, True, True), ("b" * 32, False, True)]:
        local["State"]["Running"] = running
        with pytest.raises(ValueError, match="recovery_required"):
            checks.worker_plan(NODE, boot, None, local, COMPOSE, first_boot=first)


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


@pytest.mark.parametrize("target", ["edge", NODE])
def test_host_network_listener_ownership(helpers, target):
    checks, _ = helpers
    host = "0.0.0.0"
    with socket.socket() as listener:
        listener.bind((host, 0))
        listener.listen()
        port = listener.getsockname()[1]
        bindings = [(target, port)]
        row = ["-", f"00000000:{port:04X}", "-", "0A", "-", "-", "-", "-", "-", "456"]
        with pytest.raises(ValueError, match="cannot bind"):
            checks.check_ports(bindings, COMPOSE[0], [], {}, [row])
        owned = [("cid", COMPOSE[0], target, "False", "host", "null")]
        checks.check_ports(bindings, COMPOSE[0], owned, {"cid": {"456"}}, [row])
        with pytest.raises(ValueError, match="cannot bind"):
            checks.check_ports(bindings, COMPOSE[0], owned, {"cid": {"789"}}, [row])
    checks.check_ports(bindings, COMPOSE[0], [], {}, [])


@pytest.mark.parametrize(
    ("role", "internal"),
    [
        ("web", 8088),
        ("control", 8088),
        ("communication", 8090),
        ("pg", 5432),
        ("edge", 18080),
        (NODE, 18080),
    ],
)
def test_bridge_role_owns_only_its_published_tcp_port(helpers, role, internal):
    checks, _ = helpers
    port = 18080
    bindings = [(role, port)]

    def publication(service, addresses, destination=None):
        ports = {
            destination or f"{internal}/tcp": [
                {"HostIp": ip, "HostPort": str(port)} for ip in addresses
            ]
        }
        return ("cid", COMPOSE[0], service, "False", "bridge", json.dumps(ports))

    wildcard = publication(role, ["0.0.0.0", "::"])
    tcp = [["-", "00000000:46A0", "-", "0A", "-", "-", "-", "-", "-", "456"]]
    tcp6 = [
        ["-", "00000000000000000000000000000000:46A0", "-", "0A", "-", "-", "-", "-", "-", "456"]
    ]
    checks.check_ports(bindings, COMPOSE[0], [wildcard], {}, tcp, tcp6)
    ipv4_only = publication(role, ["0.0.0.0"])
    with pytest.raises(ValueError, match="another interface"):
        checks.check_ports(bindings, COMPOSE[0], [ipv4_only], {}, tcp, tcp6)
    # The old mapping on 10.0.0.1 can be replaced, even with docker-proxy disabled.
    legacy = publication(role, ["10.0.0.1"])
    checks.check_ports(bindings, COMPOSE[0], [legacy], {}, [])
    checks.check_ports(
        bindings,
        COMPOSE[0],
        [legacy],
        {},
        [["-", "0100000A:46A0", "-", "0A", "-", "-", "-", "-", "-", "456"]],
    )
    with pytest.raises(ValueError, match="another interface"):
        checks.check_ports(
            bindings,
            COMPOSE[0],
            [legacy],
            {},
            [["-", "0200000A:46A0", "-", "0A", "-", "-", "-", "-", "-", "456"]],
        )
    for other in (publication("other", ["10.0.0.2"]), publication(role, ["::1"], "9000/tcp")):
        with pytest.raises(ValueError, match="published by"):
            checks.check_ports(bindings, COMPOSE[0], [wildcard, other], {}, [])


def test_foreign_listener_and_planned_local_role_conflicts(helpers):
    checks, _ = helpers
    rows = [["-", "0100007F:46A0", "-", "0A", "-", "-", "-", "-", "-", "456"]]
    with pytest.raises(ValueError, match="another interface"):
        checks.check_ports([("web", 18080)], COMPOSE[0], [], {}, rows)
    settings = {"WORKERS": {}, "CONTROL_ENDPOINT": "10.0.0.1:8080", "IM_ENDPOINT": "10.0.0.2:8080"}
    with pytest.raises(ValueError, match="both publish port 8080"):
        checks.host_ports(settings, ["control"], ["communication", "control"])


@pytest.mark.skipif(os.name != "posix", reason="POSIX socket reuse semantics")
def test_port_preflight_after_a_listener_with_recent_connections_stops(helpers):
    checks, _ = helpers
    host = "0.0.0.0"
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((host, 0))
        listener.listen()
        port = listener.getsockname()[1]
        with socket.create_connection(("127.0.0.1", port), timeout=3) as client:
            accepted, _ = listener.accept()
            accepted.close()
            assert client.recv(1) == b""
        with pytest.raises(ValueError, match="cannot bind"):
            checks.check_ports([(NODE, port)], COMPOSE[0], [], {}, [])
    checks.check_ports([(NODE, port)], COMPOSE[0], [], {}, [])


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


@pytest.mark.skipif(os.name != "posix", reason="Installer uses POSIX ownership and modes")
def test_combined_and_incremental_roles_keep_existing_site(helpers, tmp_path, monkeypatch):
    _, manage = helpers
    provision = importlib.import_module("provisioning")
    renderer = importlib.import_module("render")
    site, data, bundle = (tmp_path / name for name in ("site", "data", "bundle"))
    for folder in (site, data, bundle):
        folder.mkdir()
    for module in (manage, provision, renderer):
        monkeypatch.setattr(module, "STATE", site)
    monkeypatch.setattr(manage, "BUNDLE", bundle)
    monkeypatch.setenv("HOST_DATA", str(data))
    monkeypatch.setenv("HOST_SITE", str(site))
    monkeypatch.delenv("PG_SEEN", raising=False)
    monkeypatch.setattr(os, "fchown", lambda *_: None)
    monkeypatch.setattr(os, "chown", lambda *_: None)
    settings = (
        (OFFLINE / "config/site.env.example")
        .read_text()
        .replace("DATA_ROOT=/data/moss-server/data", f"DATA_ROOT={data}")
    )
    (site / "site.env").write_text(settings)
    (site / ".env").symlink_to("site.env")
    images = {role: {"ref": f"offline/{role}:test"} for role in ("app", "pg", "im", "edge")}
    (bundle / "manifest.json").write_text(json.dumps({"images": images}))

    def run(action, roles, node=""):
        monkeypatch.setattr(sys, "argv", ["manage", action, roles, node, str(bundle), "21"])
        manage.main()

    with pytest.raises(ValueError, match="fingerprint"):
        run("render", "pg")
    run("issue", "pg")
    run("render", "pg")
    model_path = site / "docker-compose.yml"
    assert model_path.read_text().startswith("name: moss-office\nservices:\n")
    pg_model = yaml.safe_load(model_path.read_bytes())
    assert list(pg_model["services"]) == ["pg"]
    pg_probe = pg_model["services"]["pg"]["healthcheck"]["test"][1]
    assert "-h pg -U mosswork_app -d mosswork " in pg_probe
    assert "-h pg -U im_app -d mosswork_im " in pg_probe
    assert model_path.stat().st_mode & 0o777 == 0o600
    # Simulate the source layout of a previous JSON-only installation.
    (site / "compose.json").write_text(json.dumps({"services": pg_model["services"]}))
    model_path.unlink()
    original_pin = (site / "site.fingerprint").read_bytes()
    run("render", "control,web,worker", NODE)
    boot = (data / NODE / "incarnation").read_bytes()
    run("render", "worker", NODE)
    assert (data / NODE / "incarnation").read_bytes() == boot
    assert (site / "site.fingerprint").read_bytes() == original_pin
    services = yaml.safe_load(model_path.read_bytes())["services"]
    assert services == json.loads((site / "compose.json").read_bytes())["services"]
    assert services["pg"] == pg_model["services"]["pg"]
    assert services[NODE]["ports"] == ["18088:18088"]
    assert "network_mode" not in services[NODE]
    assert set(services) == {
        "pg",
        "pg-preflight",
        "initialize",
        "im-migrate",
        "control",
        "web",
        NODE,
        f"migration_{NODE}",
    }
    importer = services[f"migration_{NODE}"]
    assert importer["profiles"] == ["bootstrap"]
    assert importer["network_mode"] == "host"
    assert importer["volumes"] == [f"{data}/{NODE}/app:/data/.mosswork:ro"]
    assert importer["environment"]["MOSSWORK_NODE_ID"] == NODE
    assert "MOSSWORK_NODE_TOKEN_FILE" not in importer["environment"]
    assert json.loads((site / "installed.json").read_bytes()) == ["pg", "control", "web", NODE]
    assert [
        name for name, svc in services.items() if any("docker.sock:" in v for v in svc["volumes"])
    ] == [NODE]


def test_install_clients_checks_both_before_publication_and_reuses_verified_files(
    helpers, tmp_path
):
    _, manage = helpers
    bundle, source, dest = (tmp_path / name for name in ("bundle", "source", "installed"))
    bundle.mkdir()
    source.mkdir()
    (bundle / "VERSION").write_text("v1.2.3\n")
    dmg = "mosswork-company-macos-arm64-1.2.3.dmg"
    exe = "mosswork-company-windows-amd64-1.2.3.exe"
    manifest = bundle / "clients.sha256"
    for name in (dmg, exe):
        (source / name).write_text(name)
    hashes = "".join(
        f"{hashlib.sha256(name.encode()).hexdigest()}  {name}\n" for name in (dmg, exe)
    )
    manifest.write_text(hashes)
    (source / exe).write_text("broken")
    with pytest.raises(ValueError, match="Bad SHA-256"):
        manage.install_clients(bundle, source, dest)
    assert list(dest.iterdir()) == []
    (source / exe).write_text(exe)
    manage.install_clients(bundle, source, dest)
    assert (dest / dmg).read_text() == dmg and (dest / exe).read_text() == exe
    info = (dest / exe).stat()
    source.rename(tmp_path / "unpacked-bundle-removed")
    manage.install_clients(bundle, source, dest)
    assert (dest / exe).stat().st_ino == info.st_ino
    assert (dest / exe).stat().st_mtime_ns == info.st_mtime_ns
    (dest / exe).write_text("corrupt")
    with pytest.raises(ValueError, match="Missing original"):
        manage.install_clients(bundle, source, dest)
    manifest.write_text(hashes.replace(dmg, "../invalid.dmg"))
    with pytest.raises(ValueError, match="Invalid clients.sha256"):
        manage.install_clients(bundle, source, dest)
    manifest.write_text(hashes.splitlines()[0])
    with pytest.raises(ValueError, match="Incomplete clients.sha256"):
        manage.install_clients(bundle, source, dest)
