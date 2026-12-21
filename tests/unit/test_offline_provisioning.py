"""Offline site issuance and Worker admission using real sockets and temporary credentials."""

import asyncio
import hashlib
import importlib.util
import ipaddress
import json
import os
import shutil
import socket
import ssl
import stat
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from octop.infra.db.repos.execution import ExecutionConflict
from octop.infra.execution.node_channel import NodeChannel

OFFLINE = Path(__file__).resolve().parents[2] / "docker/enterprise/offline"
pytestmark = pytest.mark.skipif(os.name != "posix", reason="The offline installer targets Linux")
NODE = "worker-a"


def load_script(name):
    spec = importlib.util.spec_from_file_location(name, OFFLINE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def site(tmp_path, monkeypatch):
    module = load_script("provisioning")
    module.STATE = tmp_path / "site"
    module.STATE.mkdir(mode=0o700)
    monkeypatch.setitem(sys.modules, "provisioning", module)
    if os.getuid():
        # The installer uses container UIDs 0 and 1000. Keep files accessible on developer hosts.
        monkeypatch.setattr(os, "fchown", lambda fd, uid, gid: None)
        monkeypatch.setattr(os, "chown", lambda path, uid, gid: None)
    return module


def settings(site, **overrides):
    values = dict(
        line.split("=", 1)
        for line in (OFFLINE / "config/site.env.example").read_text().splitlines()
        if line and not line.startswith("#")
    )
    values.update(PUBLIC_URL="http://employees.test:8080", CONTROL_URL="http://control.test:8091")
    values.update(overrides)
    path = site.STATE / "site.env"
    path.write_text("".join(f"{key}={value}\n" for key, value in values.items()))
    return site.config(path)


def certificate(name, *, issuer=None, expired=False):
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    ca = issuer is None
    issuer_name, signing_key = (subject, key) if ca else (issuer[0].subject, issuer[1])
    now = datetime.now(UTC)
    builder = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer_name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=2))
        .not_valid_after(now + timedelta(days=-1 if expired else 1))
        .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(True, False, False, False, False, ca, ca, False, False), critical=True
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(signing_key.public_key()),
            critical=False,
        )
    )
    if not ca:
        try:
            san = x509.IPAddress(ipaddress.ip_address(name))
        except ValueError:
            san = x509.DNSName(name)
        builder = builder.add_extension(x509.SubjectAlternativeName([san]), critical=False)
        builder = builder.add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
        )
    return builder.sign(signing_key, hashes.SHA256()), key


def write_certificate(site, side, pair):
    cert, key = pair
    tls = site.STATE / "tls"
    tls.mkdir(exist_ok=True)
    cert_file = tls / f"{side}-cert.pem"
    key_file = tls / f"{side}-key.pem"
    cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return cert_file, key_file


@pytest.mark.parametrize(
    "origin",
    [
        "ftp://control.test",
        "http://@control.test",
        "https://control.test:",
        "http://control.test:0",
        "https://control.test:65536",
        "http://bad..test",
        "http://.suffix.test",
        "http://bad-.test",
        "http://-label",
        "http://" + "a" * 64 + ".test",
        "https://control.test#",
        "http://control.test?",
        "https://control.test//",
        "http://control\t.test",
        "https://localhost",
        "http://0x7f000001",
        "http://127.1",
        "http://192.168.10.11",
        "http://8.8.8.8",
    ],
)
def test_invalid_origins(site, origin):
    for key in ("PUBLIC_URL", "CONTROL_URL"):
        with pytest.raises(ValueError, match=key):
            settings(site, **{key: origin})


def render(site, config, targets, monkeypatch):
    renderer = load_script("render")
    monkeypatch.setenv("HOST_SITE", str(site.STATE))
    images = {role: {"ref": "fixture"} for role in ("pg", "im", "app", "edge")}
    root = site.STATE.parent / "data"
    return renderer.render(config, targets, root, OFFLINE, images, "1000")["services"]


@pytest.mark.parametrize(
    "overrides,nano_cpus,pids",
    [
        ({"sandbox_cpus": 1.5}, 1_500_000_000, 128),
        ({"sandbox_pids_limit": 256}, 1_000_000_000, 256),
        ({"sandbox_cpus": 0.5, "sandbox_pids_limit": 200}, 500_000_000, 200),
    ],
)
def test_controlled_worker_reissue_preserves_identity(
    site, monkeypatch, overrides, nano_cpus, pids
):
    from octop.infra.execution.profiles import worker_resources

    base = settings(site)
    worker = base["WORKERS"][NODE]
    site.issue(base, "issue", "")
    token = site.material(base, NODE)["token"]
    explicit = settings(
        site, WORKERS=json.dumps([{**worker, "sandbox_cpus": 1, "sandbox_pids_limit": 128}])
    )
    assert site.material(explicit, NODE)["token"] == token
    site.material(explicit, "control")
    updated = settings(site, WORKERS=json.dumps([{**worker, **overrides}]))
    with pytest.raises(ValueError, match="Existing worker definition changed"):
        site.issue(updated, "issue", "")
    with pytest.raises(ValueError, match="Signed worker configuration differs"):
        site.material(updated, NODE)
    site.issue(updated, "configure-worker", NODE)
    assert site.material(updated, NODE)["token"] == token
    services = render(site, updated, ["control", NODE], monkeypatch)
    env = services[NODE]["environment"]
    assert int(env.get("MOSSWORK_NODE_SANDBOX_NANO_CPUS", "1000000000")) == nano_cpus
    assert int(env.get("MOSSWORK_NODE_SANDBOX_PIDS_LIMIT", "128")) == pids
    policy = worker_resources(services["initialize"]["environment"]["MOSSWORK_WORKER_RESOURCES"])
    assert policy[NODE].sandbox_nano_cpus == nano_cpus
    assert policy[NODE].sandbox_pids_limit == pids
    changed_ip = settings(site, WORKERS=json.dumps([{**worker, "ip": "192.168.10.42"}]))
    with pytest.raises(ValueError, match="Only an existing worker"):
        site.issue(changed_ip, "configure-worker", NODE)
    site.issue(base, "configure-worker", NODE)
    assert site.material(base, NODE)["token"] == token
    defaults = render(site, base, ["control", NODE], monkeypatch)[NODE]["environment"]
    assert "MOSSWORK_NODE_SANDBOX_NANO_CPUS" not in defaults
    assert "MOSSWORK_NODE_SANDBOX_PIDS_LIMIT" not in defaults


@pytest.mark.parametrize(
    "key,values",
    [
        ("sandbox_cpus", [True, None, 0, -1, 0.001, "1.0", float("nan"), float("inf")]),
        ("sandbox_pids_limit", [False, None, -1, 0, "128", 128.0, 2**63]),
    ],
)
def test_invalid_optional_limits_fail_before_signing(site, key, values):
    worker = settings(site)["WORKERS"][NODE]
    for value in values:
        with pytest.raises(ValueError, match=key):
            settings(site, WORKERS=json.dumps([{**worker, key: value}]))


@pytest.mark.parametrize("public", ["http", "https"])
@pytest.mark.parametrize("control", ["http", "https"])
def test_independent_listeners_and_material(site, monkeypatch, public, control):
    config = settings(
        site,
        PUBLIC_URL=f"{public}://employees.test:8080",
        CONTROL_URL=f"{control.upper()}://CONTROL.test.:8091/",
    )
    ca = certificate("test CA")
    for side, scheme, name in (
        ("public", public, "employees.test"),
        ("control", control, "control.test"),
    ):
        if scheme == "https":
            write_certificate(site, side, certificate(name, issuer=ca))
    if control == "https":
        (site.STATE / "tls/control-ca.pem").write_bytes(
            ca[0].public_bytes(serialization.Encoding.PEM)
        )
    site.issue(config, "issue", "")
    services = render(
        site, config, ["pg", "communication", "control", "web", "edge", NODE], monkeypatch
    )
    for role, key, internal in (
        ("pg", "PG_ENDPOINT", 5432),
        ("communication", "IM_ENDPOINT", 8090),
        ("control", "CONTROL_ENDPOINT", 8088),
        ("web", "WEB_ENDPOINT", 8088),
    ):
        assert services[role]["ports"] == [f"{config[key].split(':')[1]}:{internal}"]
    for role in ("edge", NODE):
        assert services[role]["network_mode"] == "host" and "ports" not in services[role]
    worker = config["WORKERS"][NODE]
    command = services[NODE]["command"]
    assert command[command.index("--host") + 1] == "0.0.0.0"
    assert (
        f"http://127.0.0.1:{worker['port']}/api/health/ready"
        in services[NODE]["healthcheck"]["test"]
    )
    assert (
        services["web"]["environment"]["MOSSWORK_WORKER_URL"]
        == f"http://{worker['ip']}:{worker['port']}"
    )
    assert (
        services["web"]["environment"]["MOSSWORK_CONTROL_URL"]
        == "http://" + config["CONTROL_ENDPOINT"]
    )
    assert (
        services["control"]["environment"]["MOSSWORK_IM_URL"] == "http://" + config["IM_ENDPOINT"]
    )
    assert (
        "@" + config["PG_ENDPOINT"] + "/mosswork"
        in services["control"]["environment"]["MOSSWORK_DATABASE_URL"]
    )
    env = services[NODE]["environment"]
    assert env["MOSSWORK_CONTROL_URL"] == f"{control}://control.test:8091"
    value = site.material(config, NODE)
    assert ("ca" in value) == (control == "https")
    if control == "http":
        assert env["MOSSWORK_TRUSTED_HTTP_ORIGIN"] == env["MOSSWORK_CONTROL_URL"]
        assert env["MOSSWORK_CONTROL_HTTP_IP"] == config["EDGE_IP"]
    else:
        assert services[NODE]["extra_hosts"] == ["control.test:" + config["EDGE_IP"]]
        assert "MOSSWORK_TRUSTED_HTTP_ORIGIN" not in env
    conf = (site.STATE.parent / "data/edge/nginx/site.conf").read_text()
    for side, scheme, port in (("public", public, 8080), ("control", control, 8091)):
        listen = f"listen {port}" + (" ssl;" if scheme == "https" else ";")
        assert listen in conf
        assert (f"/tls/{side}-key.pem" in conf) == (scheme == "https")
    for key in ("WEB_ENDPOINT", "CONTROL_ENDPOINT"):
        assert f"proxy_pass http://{config[key]};" in conf
    assert "location ^~ /_cluster/ { return 404; }" in conf
    web_proxy = conf.split("location / {", 1)[1].split("}", 1)[0]
    assert "proxy_set_header Host $http_host;" in web_proxy
    assert "proxy_http_version 1.1;" in web_proxy
    assert "proxy_buffering off;" in web_proxy
    assert "proxy_read_timeout 3600s;" in web_proxy
    assert "location ^~ /_cluster/worker/ {" in conf
    assert "location = /_cluster/market/object {" in conf
    assert f"allow {config['WORKERS'][NODE]['ip']};" in conf
    assert "deny all;" in conf
    if public == control == "http":
        assert not (site.STATE / "tls").exists()
        assert all(":/tls" not in mount for mount in services["edge"]["volumes"])


def test_role_credentials_and_resumable_issue(site, monkeypatch):
    config = settings(site)
    write = site.atomic

    def interrupt(path, *args):
        if path.name == "web.tar":
            raise InterruptedError
        write(path, *args)

    with monkeypatch.context() as patch:
        patch.setattr(site, "atomic", interrupt)
        with pytest.raises(InterruptedError):
            site.issue(config, "issue", "")
    store = site.STATE / "authority.json"
    authority = store.read_bytes()
    pg = site.STATE / "enrollment/outbox/pg.tar"
    pg_bytes = pg.read_bytes()
    pg.chmod(0o644)
    site.issue(config, "issue", "")
    assert store.read_bytes() == authority
    assert pg.read_bytes() == pg_bytes and stat.S_IMODE(pg.stat().st_mode) == 0o600
    old_node = (pg.parent / f"{NODE}.tar").read_bytes()
    second = {**config["WORKERS"][NODE], "id": "worker-b", "ip": "10.0.0.20"}
    extended = settings(site, WORKERS=json.dumps([config["WORKERS"][NODE], second]))
    with pytest.raises(ValueError, match="add-worker"):
        site.issue(extended, "issue", "")
    with monkeypatch.context() as patch:
        patch.setattr(site, "atomic", interrupt)
        with pytest.raises(InterruptedError):
            site.issue(extended, "add-worker", "worker-b")
    new_state = store.read_bytes()
    for _ in range(2):
        site.issue(extended, "add-worker", "worker-b")
        assert store.read_bytes() == new_state
        assert (pg.parent / f"{NODE}.tar").read_bytes() == old_node
    base = {"site", "target", "issuer", "public", "routes"}
    worker_fields = {
        "db",
        "identity",
        "token",
        "worker",
        "control",
        "edge",
        "pg_endpoint",
        "im_endpoint",
    }
    expected = {
        "control": {"db", "im_db", "identity", "admin", "key", "registry"},
        "communication": {"im_db", "identity", "cursor"},
        "pg": {"db", "im_db", "pg"},
        "edge": set(),
        "web": {"db", "identity"},
        NODE: worker_fields,
        "worker-b": worker_fields,
    }
    materials = {role: site.material(extended, role) for role in expected}
    for role, fields in expected.items():
        assert materials[role].keys() == base | fields
    control = materials["control"]
    assert control["issuer"] != control["public"]
    assert control["public"] == site.pem(
        serialization.load_pem_private_key(control["key"].encode(), None)
    )
    assert materials[NODE]["token"] != materials["worker-b"]["token"]
    assert control["registry"] == {
        node: hashlib.sha256(materials[node]["token"].encode()).hexdigest()
        for node in (NODE, "worker-b")
    }


def test_recipient_checks_before_use(site, monkeypatch):
    config = settings(site)
    site.issue(config, "issue", "")
    issuer = site.STATE
    receiver = issuer.parent / "receiver"
    inbox = receiver / "enrollment/inbox"
    inbox.mkdir(parents=True)
    shutil.copyfile(issuer / "site.fingerprint", receiver / "site.fingerprint")
    outbox = issuer / "enrollment/outbox"
    monkeypatch.setattr(site, "STATE", receiver)
    dest = inbox / f"{NODE}.tar"
    shutil.copyfile(outbox / f"{NODE}.tar", dest)
    assert site.material(config, NODE)["worker"]["id"] == NODE
    with pytest.raises(ValueError, match="configuration differs"):
        site.material({**config, "CONTROL_URL": "https://other.test"}, NODE)
    original = dest.read_bytes()
    dest.write_bytes(original.replace(b'"slots":2', b'"slots":3'))
    with pytest.raises(InvalidSignature):
        site.material(config, NODE)
    shutil.copyfile(outbox / "web.tar", dest)
    with pytest.raises(ValueError, match="recipient mismatch"):
        site.material(config, NODE)
    shutil.copyfile(outbox / "web.tar", inbox / "web.tar")
    with pytest.raises(ValueError, match="configuration differs"):
        site.material({**config, "PG_ENDPOINT": "10.0.0.11:5432"}, "web")
    with pytest.raises(ValueError, match="Missing original authority"):
        site.issue(config, "issue", "")
    (receiver / "site.fingerprint").write_text("0" * 64)
    with pytest.raises(ValueError, match="fingerprint mismatch"):
        site.material(config, "web")


@pytest.mark.parametrize(
    "name,expired,accepted",
    [
        ("control.test", False, True),
        ("wrong.test", False, False),
        ("control.test", True, False),
        ("*.test.example", False, True),
        ("192.168.10.10", False, True),
        ("192.168.10.11", False, False),
    ],
)
def test_edge_certificate_preflight(site, name, expired, accepted):
    hostname = (
        "control.test.example"
        if name.startswith("*")
        else ("192.168.10.10" if name[0].isdigit() else "control.test")
    )
    config = settings(site, CONTROL_URL="https://" + hostname)
    ca = certificate("private CA")
    write_certificate(site, "control", certificate(name, issuer=ca, expired=expired))
    site.issue(config, "issue", "")
    if accepted:
        site.material(config, "edge")
        write_certificate(site, "other", certificate(name, issuer=ca))
        shutil.copyfile(site.STATE / "tls/other-key.pem", site.STATE / "tls/control-key.pem")
        with pytest.raises(ssl.SSLError):
            site.material(config, "edge")
    else:
        with pytest.raises(ValueError, match="certificate"):
            site.material(config, "edge")


@pytest.mark.parametrize(
    "scheme,failure",
    [
        ("http", None),
        ("https", None),
        ("https", "untrusted"),
        ("https", "wrong-name"),
        ("https", "expired"),
    ],
)
async def test_node_channel_on_wire(site, monkeypatch, scheme, failure):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from unittest.mock import Mock

    import uvicorn
    from fastapi import Request
    from starlette.responses import RedirectResponse

    from octop.api.control import build_control_app

    # Use the production admission handler and a recording repository behind it.
    repo = Mock()
    repo.topology.return_value = {NODE: "http://unused"}
    app = build_control_app(
        SimpleNamespace(
            services=SimpleNamespace(execution_repo=repo),
            management_io=SimpleNamespace(run=asyncio.to_thread),
        )
    )
    received = []
    redirect = False

    @app.middleware("http")
    async def observe(request: Request, call_next):
        received.append((request.url.path, request.headers["host"]))
        if redirect:
            return RedirectResponse("/unexpected", status_code=307)
        return await call_next(request)

    files = {}
    if scheme == "https":
        ca = certificate("site CA")
        signer = certificate("foreign CA") if failure == "untrusted" else ca
        leaf = certificate(
            "other.test" if failure == "wrong-name" else "control.test",
            issuer=signer,
            expired=failure == "expired",
        )
        cert_file, key_file = write_certificate(site, "control", leaf)
        files = {"ssl_certfile": str(cert_file), "ssl_keyfile": str(key_file)}
        (site.STATE / "tls/control-ca.pem").write_bytes(
            ca[0].public_bytes(serialization.Encoding.PEM)
        )
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        origin = f"{scheme}://control.test:{port}"
        config = settings(site, CONTROL_URL=origin)
        site.issue(config, "issue", "")
        services = render(site, config, [NODE, "control"], monkeypatch)
        node = services[NODE]
        registry = site.STATE.parent / "data/control/registry/nodes.json"
        monkeypatch.setenv("MOSSWORK_NODE_REGISTRY_FILE", str(registry))
        env = node["environment"]
        mounts = {
            inside: outside
            for outside, inside, _ in (v.split(":") for v in node["volumes"] if v.endswith(":ro"))
        }
        for key in (
            "MOSSWORK_CONTROL_CA_FILE",
            "MOSSWORK_NODE_TOKEN_FILE",
            "MOSSWORK_TRUSTED_HTTP_ORIGIN",
            "MOSSWORK_CONTROL_HTTP_IP",
        ):
            if key in env:
                monkeypatch.setenv(key, mounts.get(env[key], env[key]))
            else:
                monkeypatch.delenv(key, raising=False)
        for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
            monkeypatch.setenv(name, "http://unexpected-proxy.invalid:9")
        monkeypatch.setenv("NO_PROXY", "")
        # Model Compose extra_hosts and the isolated site's private IP on loopback.
        # Trap DNS or TCP to any other destination, including environment proxies.
        resolve = socket.getaddrinfo

        def local_dns(host, *args, **kwargs):
            assert scheme == "https" and host in ("control.test", b"control.test")
            return resolve("127.0.0.1", *args, **kwargs)

        monkeypatch.setattr(socket, "getaddrinfo", local_dns)
        connect = socket.socket.connect

        def local_connect(sock, dest):
            expected_ip = config["EDGE_IP"] if scheme == "http" else "127.0.0.1"
            assert dest == (expected_ip, port)
            return connect(sock, ("127.0.0.1", port))

        monkeypatch.setattr(socket.socket, "connect", local_connect)

        server = uvicorn.Server(
            uvicorn.Config(app, lifespan="off", access_log=False, log_level="error", **files)
        )
        server.capture_signals = nullcontext
        task = asyncio.create_task(server.serve(sockets=[listener]))
        channel = NodeChannel(origin, NODE, "test-boot")
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    if task.done():
                        task.result()
                    await asyncio.sleep(0.01)
            register = {"container_id": NODE, "capacity": 1, "sandbox_slots": 1}
            if failure:
                with pytest.raises(httpx.ConnectError, match="CERTIFICATE_VERIFY_FAILED"):
                    await channel.request("register", **register)
                assert received == []
                repo.register.assert_not_called()
                return
            assert (await channel.request("register", **register))["ok"]
            assert (await channel.request("heartbeat"))["ok"]
            revoked = settings(site, CONTROL_URL=origin, REVOKED_WORKERS=json.dumps([NODE]))
            # Control can apply a local denial even before the new archive arrives.
            render(site, revoked, ["control"], monkeypatch)
            with pytest.raises(ExecutionConflict, match="executor_fenced"):
                await channel.request("heartbeat")
            site.issue(revoked, "issue", "")
            render(site, revoked, ["control"], monkeypatch)
            assert json.loads(registry.read_bytes()) == {}
            with pytest.raises(ExecutionConflict, match="executor_fenced"):
                await channel.request("register", **register)
            repo.heartbeat.assert_called_once_with(NODE, "test-boot")
            # Restoring authorization requires a new token at the Worker.
            site.issue(config, "issue", "")
            render(site, config, ["control"], monkeypatch)
            with pytest.raises(ExecutionConflict, match="executor_fenced"):
                await channel.request("register", **register)
            render(site, config, [NODE], monkeypatch)
            assert (await channel.request("register", **register))["ok"]
            redirect = True
            with pytest.raises(ExecutionConflict, match="executor_fenced"):
                await channel.request("register", **register)
            assert received == [
                ("/_cluster/worker/" + action, f"control.test:{port}")
                for action in (
                    "register",
                    "heartbeat",
                    "heartbeat",
                    "register",
                    "register",
                    "register",
                    "register",
                )
            ]
        finally:
            await channel.close()
            server.should_exit = True
            await asyncio.wait_for(task, 10)


@pytest.mark.parametrize(
    "origin,pin,ip",
    [
        ("http://control.test", "", "10.0.0.10"),
        ("http://control.test", "http://other.test", "10.0.0.10"),
        ("http://control.test", "http://control.test", "8.8.8.8"),
        ("http://10.0.0.11", "http://10.0.0.11", "10.0.0.10"),
    ],
)
def test_http_channel_requires_matching_private_pin(monkeypatch, origin, pin, ip):
    monkeypatch.setenv("MOSSWORK_TRUSTED_HTTP_ORIGIN", pin)
    monkeypatch.setenv("MOSSWORK_CONTROL_HTTP_IP", ip)
    with pytest.raises(ValueError):
        NodeChannel(origin, NODE, "boot")


def test_invalid_ca_prevents_issuance_and_private_key_is_never_exported(site):
    config = settings(site, CONTROL_URL="https://control.test")
    ca = certificate("test CA")
    leaf, leaf_key = write_certificate(site, "control", certificate("control.test", issuer=ca))
    anchor = site.STATE / "tls/control-ca.pem"
    anchor.write_bytes(leaf.read_bytes())
    with pytest.raises(ValueError, match="Expected CA"):
        site.issue(config, "issue", "")
    assert not (site.STATE / "authority.json").exists()
    ca_pem = ca[0].public_bytes(serialization.Encoding.PEM)
    anchor.write_bytes(ca_pem + leaf_key.read_bytes())
    site.issue(config, "issue", "")
    assert site.material(config, NODE)["ca"].encode() == ca_pem


def test_changed_authority_pin_and_legacy_key_stop_before_writes(site):
    config = settings(site)
    site.issue(config, "issue", "")
    store = site.STATE / "authority.json"
    pin = site.STATE / "site.fingerprint"
    original = pin.read_bytes()
    pin.write_text("0" * 64)
    authority = store.read_bytes()
    with pytest.raises(ValueError, match="fingerprint mismatch"):
        site.issue(config, "issue", "")
    assert store.read_bytes() == authority and pin.read_text() == "0" * 64
    pin.write_bytes(original)
    legacy = json.loads(authority)
    del legacy["grant_key"]
    store.write_bytes(site.encode(legacy))
    with pytest.raises(ValueError, match="Legacy shared signing key"):
        site.issue(config, "issue", "")
    assert pin.read_bytes() == original and json.loads(store.read_bytes()) == legacy


@pytest.mark.parametrize("policy", ['"worker-a"', '["missing"]', '["worker-a","worker-a"]', "[1]"])
def test_reject_invalid_revocation_policy(site, policy):
    with pytest.raises(ValueError, match="REVOKED_WORKERS"):
        settings(site, REVOKED_WORKERS=policy)


@pytest.mark.parametrize(
    "limit,error",
    [
        ({"sandbox_slots": 4096, "tasks_per_sandbox": 16}, "Aggregate worker capacity"),
        ({"sandbox_slots": 1024, "sandbox_memory": "1024g"}, "Worker sandbox memory budget"),
    ],
)
def test_only_authorized_workers_count_towards_site_limits(site, limit, error):
    first = settings(site)["WORKERS"][NODE]
    workers = json.dumps([first, {**first, "id": "worker-b", "ip": "10.0.0.20", **limit}])
    assert len(settings(site, WORKERS=workers, REVOKED_WORKERS=json.dumps([NODE]))["WORKERS"]) == 2
    with pytest.raises(ValueError, match=error):
        settings(site, WORKERS=workers)


def test_interrupted_reauthorization_keeps_new_token_and_other_recipient(site, monkeypatch):
    first = settings(site)["WORKERS"][NODE]
    workers = json.dumps([first, {**first, "id": "worker-b", "ip": "10.0.0.20"}])
    enabled = settings(site, WORKERS=workers)
    site.issue(enabled, "issue", "")
    old_token = site.material(enabled, NODE)["token"]
    other_archive = site.STATE / "enrollment/outbox/worker-b.tar"
    other_material = other_archive.read_bytes()
    revoked = settings(site, WORKERS=workers, REVOKED_WORKERS=json.dumps([NODE]))
    env = render(site, revoked, ["control"], monkeypatch)["initialize"]["environment"]
    assert set(json.loads(env["MOSSWORK_WORKER_URLS"])) == {NODE, "worker-b"}
    assert json.loads(env["MOSSWORK_REVOKED_WORKERS"]) == [NODE]
    assert set(json.loads(env["MOSSWORK_WORKER_RESOURCES"])) == {"worker-b"}
    site.issue(revoked, "issue", "")
    assert set(site.material(revoked, "control")["registry"]) == {"worker-b"}
    write = site.atomic

    def fail_before_distribution(path, *args):
        if path.name == "control.tar":
            raise InterruptedError
        write(path, *args)

    with monkeypatch.context() as patch:
        patch.setattr(site, "atomic", fail_before_distribution)
        with pytest.raises(InterruptedError):
            site.issue(enabled, "issue", "")
    store = site.STATE / "authority.json"
    committed = store.read_bytes()
    assert NODE not in site.material(enabled, "control")["registry"]
    env = render(site, enabled, ["control"], monkeypatch)["initialize"]["environment"]
    assert json.loads(env["MOSSWORK_REVOKED_WORKERS"]) == [NODE]
    assert set(json.loads(env["MOSSWORK_WORKER_RESOURCES"])) == {"worker-b"}
    site.issue(enabled, "issue", "")
    env = render(site, enabled, ["control"], monkeypatch)["initialize"]["environment"]
    assert json.loads(env["MOSSWORK_REVOKED_WORKERS"]) == []
    assert set(json.loads(env["MOSSWORK_WORKER_RESOURCES"])) == {NODE, "worker-b"}
    assert store.read_bytes() == committed
    assert other_archive.read_bytes() == other_material
    token = site.material(enabled, NODE)["token"]
    assert token != old_token
    assert (
        site.material(enabled, "control")["registry"][NODE]
        == hashlib.sha256(token.encode()).hexdigest()
    )


def test_customer_pg_material_and_worker_expansion(site, monkeypatch):
    from urllib.parse import parse_qs, unquote, urlsplit

    monkeypatch.syspath_prepend(str(OFFLINE))
    config = settings(site, PG_MODE="customer", PG_ENDPOINT="")
    path = site.STATE / "customer-pg.json"
    entries = json.loads((OFFLINE / "config/customer-pg.json.example").read_bytes())
    password = "p:@ /?$%+#汉字"
    entries["business"]["password"] = password
    entries["communication"]["url"] += "&application_name=customer-im"
    path.write_text(json.dumps(entries))
    path.chmod(0o600)
    ca_dir = site.STATE / "pg-ca"
    ca_dir.mkdir()
    ca_bytes = certificate("customer-pg")[0].public_bytes(serialization.Encoding.PEM)
    (ca_dir / "business.pem").write_bytes(ca_bytes)
    site.issue(config, "issue", "")
    assert not (site.STATE / "enrollment/outbox/pg.tar").exists()
    assert (
        not {"db", "im_db", "pg"} & json.loads((site.STATE / "authority.json").read_bytes()).keys()
    )
    for role in ("control", "web", NODE, "communication", "edge"):
        packet = site.material(config, role)
        assert ("business_pg" in packet) == (role in ("control", "web", NODE))
        assert ("communication_pg" in packet) == (role in ("control", "communication"))
    model = render(site, config, ["control", "web", NODE, "edge", "communication"], monkeypatch)
    assert entries["communication"]["url"] not in json.dumps(model) and password not in json.dumps(
        model
    )
    for role in (
        "control",
        "web",
        NODE,
        "initialize",
        "im-migrate",
        "communication",
        "pg-preflight",
    ):
        svc = model[role]
        mounts = {v.split(":")[1]: Path(v.split(":")[0]) for v in svc["volumes"]}
        for purpose, key in (
            ("business", "MOSSWORK_DATABASE_URL"),
            ("communication", "MOSSWORK_IM_DATABASE_URL"),
        ):
            allowed = role == "pg-preflight" or (role in ("im-migrate", "communication")) == (
                purpose == "communication"
            )
            assert (key + "_FILE" in svc["environment"]) == allowed
            assert key not in svc["environment"]
            if not allowed:
                assert f"/run/secrets/{purpose}-pg.url" not in mounts
                continue
            secret = mounts[svc["environment"][key + "_FILE"]]
            assert stat.S_IMODE(secret.stat().st_mode) == 0o400
            if purpose == "business":
                url = urlsplit(secret.read_text())
                assert unquote(url.password) == password
                assert mounts[parse_qs(url.query)["sslrootcert"][0]].read_bytes() == ca_bytes
            else:
                assert secret.read_text() == entries[purpose]["url"]
    old = (site.STATE / "enrollment/outbox/worker-a.tar").read_bytes()
    config["WORKERS"]["worker-b"] = {"id": "worker-b", "ip": "10.2.0.7", "port": 8444, "slots": 2}
    site.issue(config, "add-worker", "worker-b")
    assert (site.STATE / "enrollment/outbox/worker-a.tar").read_bytes() == old
    assert (
        site.material(config, "worker-b")["business_pg"]
        == site.material(config, NODE)["business_pg"]
    )
    node_before = site.material(config, NODE)["business_pg"]
    entries["business"]["password"] += "-rotated"
    path.write_text(json.dumps(entries))
    with pytest.raises(ValueError, match="prepare-site"):
        site.issue(config, "add-worker", "worker-b")
    site.issue(config, "prepare", "")
    assert site.material(config, NODE)["business_pg"] != node_before
    entries["business"]["host"] = "wrong.example"
    path.write_text(json.dumps(entries))
    with pytest.raises(ValueError, match="target changed"):
        site.issue(config, "issue", "")
    with pytest.raises(ValueError, match="mode requires migration"):
        site.issue(settings(site), "issue", "")


def test_invalid_customer_connections_hide_credentials(site, monkeypatch):
    monkeypatch.syspath_prepend(str(OFFLINE))
    config = settings(site, PG_MODE="customer", PG_ENDPOINT="")
    path = site.STATE / "customer-pg.json"
    url = "postgresql://user:private-fixture@db.example:5432/app"
    for other in (
        {"url": url},
        {"url": url.replace("/app", "/im?host=other.example")},
        {"url": url.replace(":5432", ":bad")},
        {"url": url.replace("5432/app", "5432/im"), "password": "private-fixture"},
    ):
        path.write_text(json.dumps({"business": {"url": url}, "communication": other}))
        path.chmod(0o600)
        with pytest.raises(ValueError) as exc:
            site.issue(config, "issue", "")
        assert "private-fixture" not in str(exc.value)
        assert not (site.STATE / "authority.json").exists()
    path.chmod(0o644)
    with pytest.raises(ValueError, match="0600"):
        site.issue(config, "issue", "")


def test_legacy_site_without_pg_mode(site):
    cfg = settings(site)
    site.issue(cfg, "issue", "")
    original = (site.STATE / "enrollment/outbox/worker-a.tar").read_bytes()
    path = site.STATE / "site.env"
    path.write_text(
        "\n".join(line for line in path.read_text().splitlines() if not line.startswith("PG_MODE="))
    )
    legacy = site.config(path)
    assert legacy["PG_MODE"] == "issued"
    assert site.material(legacy, NODE)["pg_endpoint"] == legacy["PG_ENDPOINT"]
    site.issue(legacy, "issue", "")
    assert original == (site.STATE / "enrollment/outbox/worker-a.tar").read_bytes()
