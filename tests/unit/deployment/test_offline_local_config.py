"""Render new offline hosts in isolation with the same settings consumed by Compose."""

import importlib
import json
import os
import runpy
import sys
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest

OFFLINE = Path(__file__).resolve().parents[3] / "docker/enterprise/offline"
pytestmark = pytest.mark.skipif(os.name != "posix", reason="Linux offline installer")

BUSINESS = """DB_NAME=business
DB_USER=business_login
DB_PASSWORD='testing!/#$@'
"""
COMMUNICATION = """IM_DB_NAME=communication
IM_DB_USER=communication_login
IM_DB_PASSWORD=im-secret
"""
REMOTE = "DB_HOST=10.0.1.159\nDB_PORT=19182\nIM_DB_HOST=10.0.1.159\nIM_DB_PORT=19182\n"


@pytest.fixture
def host(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(OFFLINE))
    modules = [importlib.import_module(name) for name in ("provisioning", "render", "local_config")]
    for module in modules:
        monkeypatch.setattr(module, "STATE", tmp_path)
    provisioning, render, local = modules
    monkeypatch.setattr(os, "chown", lambda *args: None)
    monkeypatch.setattr(os, "fchown", lambda *args: None)
    monkeypatch.setenv("HOST_SITE", str(tmp_path))
    path = tmp_path / "config/site.env"
    path.parent.mkdir()

    def configure(roles, extra, *, join=False):
        path.write_text(f"SITE_ID=office\nROLES={roles}\n" + extra)
        path.chmod(0o600)
        local.prepare(tmp_path, str(tmp_path))
        settings = provisioning.config(tmp_path / ".env")
        if join:
            worker = {
                "identity": "a" * 64,
                "token": "test-token",
                "public": "grant-public",
                "im_endpoint": "10.0.1.158:8090",
                "public_url": "http://10.0.1.158:19180",
            }
            provisioning.atomic(tmp_path / "secrets/worker.json", provisioning.encode(worker))
        targets = [
            settings["WORKER_ID"] if k == "worker" else k for k in settings["ROLES"].split(",")
        ]
        images = {kind: {"ref": "test:" + kind} for kind in ("pg", "app", "im", "edge")}
        services = render.render(settings, targets, tmp_path / "data", tmp_path, images, "42")[
            "services"
        ]
        return settings, services

    return configure


@pytest.mark.parametrize(
    ("value", "mode"), [("", "none"), (" none ", "none"), (" BrIdGe ", "bridge")]
)
def test_worker_network_is_a_persistent_deployment_setting(host, tmp_path, value, mode):
    text = "APP_IP=10.0.1.158\nWORKER_ID=worker-a\n" + BUSINESS + COMMUNICATION
    key = "MOSSWORK_SANDBOX_NETWORK"
    original, services = host("all-in-one", text, join=True)
    assert services["worker-a"]["environment"][key] == "none"
    for _ in range(2):
        settings, rendered = host("all-in-one", text + f"{key}={value}\n")
        assert settings[key] == mode and settings["WORKERS"] == original["WORKERS"]
        assert rendered["worker-a"]["environment"][key] == mode
        assert all(
            key not in svc.get("environment", {})
            for role, svc in rendered.items()
            if role != "worker-a"
        )
    with pytest.raises(ValueError, match=key):
        host("all-in-one", text + f"{key}=host\n")
    assert f"{key}={mode}" in (tmp_path / ".env").read_text().splitlines()


@pytest.mark.parametrize(
    "field,expected", [("", 30), ("SANDBOX_SLOTS=", 30), ("SANDBOX_SLOTS=10", 10)]
)
def test_worker_container_limit(host, field, expected):
    text = f"APP_IP=10.0.1.158\nWORKER_ID=worker-a\n{field}\n"
    _, services = host("all-in-one", text + BUSINESS + COMMUNICATION, join=True)
    env = services["worker-a"]["environment"]
    assert env["MOSSWORK_NODE_SANDBOX_SLOTS"] == str(expected)
    assert env["MOSSWORK_NODE_CAPACITY"] == str(expected)


@pytest.mark.parametrize(
    "field,expected", [("", 30), ("SANDBOX_SLOTS=", 30), ("SANDBOX_SLOTS=20", 20)]
)
def test_upgrade_uses_operator_limit_over_generated_default(host, tmp_path, field, expected):
    from unittest.mock import Mock

    from upgrade_host import upgrade_capacity

    text = "APP_IP=10.0.1.158\nWORKER_ID=worker-a\nSANDBOX_SLOTS=2\n"
    settings, _ = host("all-in-one", text + BUSINESS + COMMUNICATION, join=True)
    operator = tmp_path / "config/site.env"
    operator.write_text(operator.read_text().replace("SANDBOX_SLOTS=2", field))
    identity = tmp_path / "secrets/worker.json"
    identity.write_text(json.dumps({"node": "worker-a", "resources": {"sandbox_slots": 2}}))
    conn = Mock()
    registration = {"digest": "registered", "desired": {"resources": {"sandbox_slots": 2}}}
    conn.execute.return_value.fetchone.side_effect = [(json.dumps(registration),), ("batch",), (1,)]
    output = tmp_path / "output"
    upgrade_capacity(conn, "batch", settings, ["worker-a"], operator, tmp_path / ".env", output)
    config = importlib.import_module("provisioning").config(output / "env")
    assert config["WORKERS"]["worker-a"]["sandbox_slots"] == expected
    assert (
        json.loads((output / "worker.json").read_bytes())["resources"]["sandbox_slots"] == expected
    )
    assert (
        json.loads(conn.execute.call_args.args[1][0])["desired"]["resources"]["sandbox_slots"]
        == expected
    )


@pytest.mark.parametrize("role", ["all-in-one", "app,worker", "pg", "app", "worker"])
def test_handbook_example_renders_local_services(host, role):
    guide = (OFFLINE / "README-运维.md").read_text()
    examples = [block.split("```", 1)[0] for block in guide.split("```dotenv\n")[1:]]
    (example,) = [block for block in examples if f"ROLES={role}\n" in block]
    assert example.startswith(f"SITE_ID=office\nROLES={role}\n")
    fields = example.split("\n", 2)[2]
    fields = fields.replace("<业务库密码>", "test-business").replace("<通信库密码>", "test-im")
    _, services = host(role, fields, join=role in {"all-in-one", "app,worker", "worker"})
    assert ("pg" in services) == (role in {"pg", "all-in-one"})
    assert ("control" in services) == (role in {"all-in-one", "app", "app,worker"})
    assert ("worker-a" in services) == (role in {"all-in-one", "app,worker", "worker"})


def test_all_in_one_reuses_identity_and_mounts_secrets(host, tmp_path):
    text = "APP_IP=10.0.1.158\nWORKER_ID=worker-a\n" + BUSINESS + COMMUNICATION
    settings, services = host("all-in-one", text, join=True)
    assert settings["WORKER_JOIN_URL"] == "https://10.0.1.158:19181"
    assert (tmp_path / "tls/control-ca.pem").is_file()
    assert set(services) == {
        "pg",
        "communication",
        "control",
        "web",
        "edge",
        "worker-a",
        "initialize",
        "pg-preflight",
        "im-migrate",
        "migration_worker-a",
    }
    saved = (tmp_path / "secrets/local.json").read_bytes()
    for sensitive in ("testing!", "im-secret", "test-token", json.loads(saved)["admin"]):
        assert sensitive not in json.dumps(services)
        assert sensitive not in (tmp_path / ".env").read_text()
    assert services["pg"]["environment"]["DB_NAME"] == "business"
    assert services["pg"]["environment"]["POSTGRES_PASSWORD_FILE"] == "/run/secrets/bootstrap"
    assert "$$DB_PASSWORD_FILE" in services["pg"]["healthcheck"]["test"][1]
    assert {role: svc["ports"] for role, svc in services.items() if "ports" in svc} == {
        "pg": ["19182:5432"],
        "communication": ["8090:8090"],
        "control": ["18081:8088"],
        "web": ["18080:8088"],
        "edge": ["19180:19180", "19181:19181"],
        "worker-a": ["19186:19186"],
    }
    assert all("network_mode" not in svc for svc in services.values())
    assert services["worker-a"]["command"][-1] == "19186"
    assert (
        services["worker-a"]["healthcheck"]["test"][-1] == "http://127.0.0.1:19186/api/health/ready"
    )
    assert "--resolve 10.0.1.158:19180:127.0.0.1" in services["edge"]["healthcheck"]["test"][-1]
    nginx = (tmp_path / "data/edge/nginx/site.conf").read_text()
    assert "listen 19180;" in nginx and "listen 19181 ssl;" in nginx
    assert "proxy_pass http://10.0.1.158:18080;" in nginx
    assert "proxy_pass http://10.0.1.158:18081;" in nginx
    for role in ("control", "worker-a"):
        url = urlsplit((tmp_path / f"data/{role}/secrets/business-pg.url").read_text())
        assert url.hostname == "pg" and url.port == 5432 and url.query == "sslmode=disable"
        assert unquote(url.password) == "testing!/#$@"
    join = urlsplit(json.loads(saved)["worker_pg"]["url"])
    assert join.hostname == "127.0.0.1" and join.port == 19182
    host("all-in-one", text)
    assert (tmp_path / "secrets/local.json").read_bytes() == saved


def test_zero_worker_control_uses_dynamic_routes_and_external_credentials(host, tmp_path):
    text = "APP_IP=10.0.1.158\nWORKER_JOIN_URL=http://10.0.1.158:19181\n"
    settings, services = host("app,web", text + REMOTE + BUSINESS + COMMUNICATION)
    assert not settings["WORKERS"]
    assert "pg" not in services
    assert "MOSSWORK_WORKER_URL" not in services["web"]["environment"]
    assert "MOSSWORK_NODE_REGISTRY_FILE" not in services["control"]["environment"]
    for role in ("initialize", "control", "web"):
        assert services[role]["environment"]["MOSSWORK_DYNAMIC_WORKERS"] == "1"
    assert "deny all;" not in (tmp_path / "data/edge/nginx/site.conf").read_text()
    assert not (tmp_path / "data/web/secrets/communication-pg.url").exists()
    assert not (tmp_path / "data/communication/secrets/business-pg.url").exists()
    (tmp_path / "installed.json").write_text('["communication","web","control","edge"]')
    with pytest.raises(ValueError, match="迁移"):
        host("app", text + REMOTE.replace("159", "160") + BUSINESS + COMMUNICATION)


def test_pg_only_does_not_require_app_addresses(host):
    settings, services = host("pg", BUSINESS + COMMUNICATION)
    assert not settings["WORKERS"] and set(services) == {"pg"}
    assert services["pg"]["ports"] == ["19182:5432"]


def test_remote_worker_requires_only_business_database(host, tmp_path):
    text = "WORKER_IP=10.0.1.29\nWORKER_ID=worker-a\nWORKER_PORT=9283\nWORKER_JOIN_URL=http://10.0.1.158:19181\n"
    _, services = host("worker", text + BUSINESS + "DB_HOST=10.0.1.159\nDB_PORT=19182\n", join=True)
    env = services["worker-a"]["environment"]
    assert env["MOSSWORK_CONTROL_HTTP_IP"] == "10.0.1.158"
    assert env["MOSSWORK_IM_URL"] == "http://10.0.1.158:8090"
    assert "MOSSWORK_IM_DATABASE_URL_FILE" not in env
    assert services["worker-a"]["ports"] == ["9283:9283"]
    db = urlsplit((tmp_path / "data/worker-a/secrets/business-pg.url").read_text())
    assert db.hostname == "10.0.1.159" and db.port == 19182


def test_edge_multiple_webs_and_local_web_identity(host, tmp_path):
    fields = (
        "APP_IP=10.0.1.158\nWORKER_JOIN_URL=http://10.0.1.158:19181\n"
        "WEB_ENDPOINTS=10.0.1.158:18080, 10.0.1.29:18080\n"
    )
    _, services = host("app", fields + REMOTE + BUSINESS + COMMUNICATION)
    assert services["web"]["environment"]["MOSSWORK_NODE_ID"] == "web@10.0.1.158:18080"
    nginx = (tmp_path / "data/edge/nginx/site.conf").read_text()
    assert "least_conn;" in nginx and "zone moss_web" in nginx
    for ip in ("10.0.1.158", "10.0.1.29"):
        assert f"server {ip}:18080 max_fails=1 fail_timeout=10s;" in nginx
    assert "proxy_pass http://moss_web;" in nginx
    assert "non_idempotent" not in nginx
    assert "location ^~ /_cluster/ { return 404; }" in nginx
    assert "proxy_request_buffering off;" in nginx


def test_control_without_web_bootstraps_identity_and_discovers_peers(host, tmp_path):
    fields = (
        "APP_IP=10.0.1.29\nWORKER_IP=10.0.1.29\nWORKER_ID=worker-a\n"
        "WORKER_JOIN_URL=http://10.0.1.29:19181\n"
        "CONTROL_ENDPOINT=10.0.1.29:19185\nIM_ENDPOINT=10.0.1.29:19183\n"
        + REMOTE
        + BUSINESS
        + COMMUNICATION
    )
    roles = "communication,control,edge,worker"
    settings, services = host(roles, fields, join=True)
    assert "web" not in services and "WEB_ENDPOINT" not in settings
    assert settings["WEB_DISCOVERY"] == "auto"
    edge = services["edge"]
    assert "edge-sync" in edge["healthcheck"]["test"][-1]
    assert edge["environment"]["EDGE_CONTROL"] == "10.0.1.29:19185"
    assert all("docker.sock" not in v and "im_identity" not in v for v in edge["volumes"])
    identity = (tmp_path / "secrets/im-identity").read_text()
    assert len(identity) >= 32
    assert (tmp_path / "data/communication/secrets/identity").read_text() == identity
    assert (tmp_path / "data/control/secrets/im_identity").read_text() == identity
    edge_key = (tmp_path / "data/edge/secrets/edge_key").read_text()
    assert identity != edge_key and edge_key not in json.dumps(services)
    cache = tmp_path / "data/edge/discovery/peers.conf"
    assert cache.read_text() == ""
    cache.write_text("server 10.0.1.160:19184;\n")
    host(roles, fields, join=True)
    assert "10.0.1.160" in cache.read_text()
    assert (tmp_path / "secrets/im-identity").read_text() == identity


def test_discovery_is_opt_in_for_app_and_exclusive_with_manual_endpoints(host, tmp_path):
    fields = "APP_IP=10.0.1.158\n" + REMOTE + BUSINESS + COMMUNICATION
    settings, services = host("app", fields)
    assert "WEB_DISCOVERY" not in settings
    assert not services["edge"]["environment"].get("EDGE_KEY_FILE")
    _, automatic = host("app", fields + "WEB_DISCOVERY=auto\n")
    assert "EDGE_KEY_FILE" in automatic["edge"]["environment"]
    assert automatic["web"]["environment"]["MOSSWORK_NODE_ID"] == "web@10.0.1.158:18080"
    with pytest.raises(ValueError, match="WEB_DISCOVERY"):
        host("app", fields + "WEB_DISCOVERY=auto\nWEB_ENDPOINTS=10.0.1.158:18080\n")
    with pytest.raises(ValueError, match="WEB_DISCOVERY"):
        host("app", fields + "WEB_DISCOVERY=on\n")
    with pytest.raises(ValueError, match="WEB_DISCOVERY"):
        host("edge", "WEB_DISCOVERY=auto\nWEB_ENDPOINT=10.0.1.158:18080\n")


@pytest.mark.parametrize("role", ["web", "communication", "edge"])
def test_split_roles_claim_once_and_reuse_local_material(host, tmp_path, monkeypatch, role):
    import secrets

    import httpx

    from octop.infra.execution.role_credentials import edge_key, role_digest, seal_role

    local = importlib.import_module("local_config")
    identity, code = secrets.token_hex(32), secrets.token_urlsafe(32)
    fields = (
        "CONTROL_ENDPOINT=10.0.1.29:19185\nIM_ENDPOINT=10.0.1.29:19183\n"
        "PUBLIC_URL=http://10.0.1.29:19180\nWORKER_JOIN_URL=http://10.0.1.29:19181\n"
    )
    if role == "web":
        fields += "WEB_ENDPOINT=10.0.1.160:19184\n" + REMOTE + BUSINESS
    if role == "communication":
        fields += REMOTE + COMMUNICATION
    calls = []

    def reply(request):
        assert str(request.url) == "http://10.0.1.29:19185/_cluster/roles/join"
        assert code not in request.content.decode()
        assert json.loads(request.content) == {
            "site": "office",
            "role": role,
            "digest": role_digest(code),
        }
        calls.append(request.url)
        return httpx.Response(200, json={"sealed": seal_role(code, "office", role, identity)})

    original = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **kw: original(transport=httpx.MockTransport(reply), **kw)
    )
    with pytest.raises(local.JoinRequired) as required:
        host(role, fields)
    assert required.value.role == role
    assert not required.value.start_pg
    local.prepare(tmp_path, str(tmp_path), code)
    _, services = host(role, fields)
    assert len(calls) == 1 and code not in json.dumps(services)
    assert code not in (tmp_path / "secrets/local.json").read_text()
    if role == "edge":
        assert not (tmp_path / "secrets/im-identity").exists()
        assert (tmp_path / "data/edge/secrets/edge_key").read_text() == edge_key("office", identity)
    else:
        assert (tmp_path / "secrets/im-identity").read_text() == identity
        (tmp_path / "secrets/im-identity").unlink()
        with pytest.raises(ValueError, match="im-identity"):
            host(role, fields)


@pytest.mark.parametrize("role", ["web", "communication", "edge"])
def test_pg_starts_before_remote_role_enrollment(host, tmp_path, monkeypatch, role):
    local = importlib.import_module("local_config")
    provisioning = importlib.import_module("provisioning")
    fields = (
        "CONTROL_ENDPOINT=10.0.1.29:18081\nIM_ENDPOINT=10.0.1.159:8090\n"
        "PUBLIC_URL=http://10.0.1.159:19180\nWORKER_JOIN_URL=http://10.0.1.159:19181\n"
        + ("WEB_ENDPOINT=10.0.1.159:18080\n" if role == "web" else "")
        + BUSINESS
        + COMMUNICATION
    )
    with pytest.raises(local.JoinRequired) as required:
        host("pg," + role, fields)
    assert required.value.role == role and required.value.start_pg
    settings = provisioning.config(tmp_path / ".env")
    pg = local.local_material(tmp_path, settings, "pg")
    pin = (tmp_path / "site.fingerprint").read_bytes()
    record = tmp_path / "installed.json"
    record.write_text('["pg"]')
    with pytest.raises(local.JoinRequired) as retry:
        local.prepare(tmp_path, str(tmp_path))
    assert retry.value.start_pg
    monkeypatch.setattr(local, "claim_material", lambda fields, name, code: "s" * 64)
    local.prepare(tmp_path, str(tmp_path), "test")
    assert "pending_role" not in json.loads((tmp_path / "secrets/local.json").read_bytes())
    assert pg == local.local_material(tmp_path, settings, "pg")
    assert pin == (tmp_path / "site.fingerprint").read_bytes()
    assert (
        local.local_material(tmp_path, settings, role)["edge_key" if role == "edge" else "identity"]
        == "s" * 64
    )
    record.write_text(json.dumps(["pg", role]))
    if role != "edge":
        (tmp_path / "secrets/im-identity").unlink()
        with pytest.raises(ValueError, match="im-identity"):
            local.prepare(tmp_path, str(tmp_path), "test")


@pytest.mark.parametrize(
    "other",
    [
        "10.0.1.1:80",
        "8.8.8.8:80",
        "10.0.1.1:0",
        "10.0.1.1:18081",
        "10.0.1.1:19180",
        "10.0.1.1:90;bad",
        "",
    ],
)
def test_edge_rejects_unsafe_peers(host, other):
    with pytest.raises(ValueError):
        host(
            "edge",
            "APP_IP=10.0.1.1\nCONTROL_ENDPOINT=10.0.1.1:18081\n"
            "WORKER_JOIN_URL=http://10.0.1.1:19181\nWEB_ENDPOINTS=10.0.1.1:80," + other,
        )


def test_edge_only_requires_no_database(host):
    _, services = host(
        "edge",
        "PUBLIC_URL=http://10.0.1.160:19180\nWORKER_JOIN_URL=http://10.0.1.160:19181\nWEB_ENDPOINT=10.0.1.158:18080\nCONTROL_ENDPOINT=10.0.1.158:18081\n",
    )
    assert set(services) == {"edge"}


def test_split_communication_waits_for_control_with_only_im_credentials(host, tmp_path):
    root = tmp_path / "secrets"
    root.mkdir()
    identity = root / "im-identity"
    identity.write_text("m" * 64)
    identity.chmod(0o600)
    _, services = host(
        "pg,communication", "IM_ENDPOINT=10.0.1.161:8090\n" + BUSINESS + COMMUNICATION
    )
    assert set(services) == {"pg", "communication", "im-ready"}
    ready = services["im-ready"]
    assert ready["profiles"] == ["bootstrap"]
    assert ready["command"] == ["python", "/initialize.py", "--wait-im"]
    assert set(ready["environment"]) == {
        "MOSSWORK_IM_DATABASE_URL_FILE",
        "MOSSWORK_OFFLINE_PG_FINGERPRINT",
    }
    assert all("business" not in path for path in ready["volumes"])
    assert f"{tmp_path}/compose/im-migrations.json:/im-migrations.json:ro" in ready["volumes"]


@pytest.mark.parametrize(
    "case", ["ready", "wrong-binding", "timeout", "invalid", "no-binding", "no-migrations"]
)
def test_wait_im_only_reads_the_migration_state(tmp_path, monkeypatch, case):
    import time

    import psycopg

    class Probe:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def execute(self, sql):
            assert sql.startswith("SELECT ")
            self.sql = sql
            return self

        def fetchone(self):
            assert "to_regclass" in self.sql
            return (
                None if case == "no-binding" else "binding",
                None if case == "no-migrations" else "migrations",
            )

        def fetchall(self):
            if "schema_migrations" in self.sql:
                return [(1,), (3 if case == "timeout" else 2,), (7,)]
            return [("other" if case == "wrong-binding" else "site", "communication")]

    probe = Probe()
    now = [0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    monkeypatch.setattr(time, "sleep", lambda duration: now.__setitem__(0, now[0] + duration))
    monkeypatch.setattr(psycopg, "connect", lambda *args, **kwargs: probe)
    monkeypatch.setattr(sys, "argv", ["initialize.py", "--wait-im"])
    monkeypatch.setenv("MOSSWORK_OFFLINE_PG_FINGERPRINT", "site")
    url = tmp_path / "im.url"
    url.write_text("postgresql://fixture")
    monkeypatch.setenv("MOSSWORK_IM_DATABASE_URL_FILE", str(url))
    script = tmp_path / "initialize.py"
    script.write_bytes((OFFLINE / "initialize.py").read_bytes())
    (tmp_path / "im-migrations.json").write_text("[1, 2, 2]" if case == "invalid" else "[1, 2, 7]")
    with pytest.raises(SystemExit) as result:
        runpy.run_path(str(script), run_name="__main__")
    if case == "ready":
        assert result.value.code == 0
    elif case == "invalid":
        assert "清单无效" in str(result.value)
    elif case == "wrong-binding":
        assert "归属不匹配" in str(result.value)
    else:
        message = str(result.value)
        assert "超时" in message and "期望迁移编号 [1, 2, 7]" in message
        assert {
            "timeout": "实际为 [1, 3, 7]",
            "no-binding": "尚未创建通信库绑定表",
            "no-migrations": "尚未创建 schema_migrations 表",
        }[case] in message
        assert "postgresql://" not in message


@pytest.mark.parametrize("mark", [".env", "authority.json", "site.env", ".site-dir"])
def test_existing_legacy_installation_is_not_overwritten(host, tmp_path, mark):
    original = tmp_path / mark
    original.write_text("SITE_ID=legacy\n")
    with pytest.raises(ValueError, match="原安装目录"):
        host("pg", BUSINESS + COMMUNICATION)
    assert original.read_text() == "SITE_ID=legacy\n"
    assert not (tmp_path / "secrets/local.json").exists()


@pytest.mark.parametrize(
    "roles,extra,match",
    [
        ("other", "", "ROLES"),
        ("pg", "DB_PASSWORD=sensitive\nDB_PASSWORD=hidden", "重复设置"),
        ("pg", "DB_PASSWORD=<password>", "请替换"),
        ("pg", "DB_PASSWORD='<业务库密码>'", "请替换 DB_PASSWORD"),
        ("pg", "IM_DB_PASSWORD=<通信库密码>", "请替换 IM_DB_PASSWORD"),
        ("pg", "PG_MODE=customer", "新站"),
        (
            "app",
            "APP_IP=10.0.1.158\nPUBLIC_PORT=18080\n" + REMOTE + BUSINESS + COMMUNICATION,
            "冲突",
        ),
        ("communication", "IM_ENDPOINT=10.0.1.158:8090\n" + REMOTE + COMMUNICATION, "im-identity"),
        ("worker", "WORKER_JOIN_URL=http://8.8.8.8:8080\n", "private IPv4"),
        ("worker", "APP_IP=10.0.1.158\nWORKER_ID=one\n" + REMOTE + BUSINESS, "WORKER_JOIN_URL"),
        (
            "worker",
            "APP_IP=10.0.1.158\nWORKER_ID=one\nWORKER_JOIN_URL=https://10.0.1.160:19181\n"
            + REMOTE
            + BUSINESS,
            "WORKER_IP",
        ),
        ("app", "APP_IP=10.0.1.158\nIM_ENDPOINT=10.0.1.161:8090\n", "IM_ENDPOINT 与 APP_IP"),
        (
            "app",
            "APP_IP=10.0.1.158\nPUBLIC_URL=http://10.0.1.158:80\nPUBLIC_PORT=19180\n",
            "PUBLIC_URL 与 PUBLIC_PORT",
        ),
        (
            "app",
            "APP_IP=10.0.1.158\nWORKER_JOIN_URL=https://10.0.1.158:81\nCONTROL_PORT=19181\n",
            "WORKER_JOIN_URL 与 CONTROL_PORT",
        ),
        ("control,web", "APP_IP=10.0.1.158\n", "IM_ENDPOINT"),
    ],
)
def test_rejects_invalid_host_before_deployment(host, roles, extra, match):
    with pytest.raises(ValueError, match=match) as error:
        host(roles, extra)
    assert "sensitive" not in str(error.value)


def test_interrupted_render_does_not_publish_roles(host, tmp_path, monkeypatch):
    local = importlib.import_module("local_config")
    manage = importlib.import_module("manage")
    monkeypatch.setattr(manage, "STATE", tmp_path)
    monkeypatch.setattr(manage, "BUNDLE", tmp_path)
    path = tmp_path / "config/site.env"
    path.write_text("SITE_ID=office\nROLES=pg\n" + BUSINESS + COMMUNICATION)
    path.chmod(0o600)
    local.prepare(tmp_path, str(tmp_path))
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("HOST_DATA", str(data))
    (tmp_path / "manifest.json").write_text('{"images":{"pg":{"ref":"test:pg"}}}')
    args = ["manage.py", "render", "pg", "", str(tmp_path), "42"]
    monkeypatch.setattr(sys, "argv", args)
    manage.main()
    saved = (tmp_path / "secrets/local.json").read_bytes()
    local.prepare(tmp_path, str(tmp_path))
    manage.main()
    assert (tmp_path / "secrets/local.json").read_bytes() == saved
    assert not (tmp_path / "installed.json").exists()
    assert json.loads((tmp_path / "pending-render.json").read_text()) == ["pg"]
    args[1] = "complete"
    manage.main()
    assert json.loads((tmp_path / "installed.json").read_text()) == ["pg"]
    assert not (tmp_path / "pending-render.json").exists()


def test_managed_database_identity(host):
    checker = importlib.import_module("check_customer_pg")

    class Connection:
        rows = [("office", "business", "12345")]

        def execute(self, query):
            return self

        def fetchone(self):
            return (bool(self.rows),)

        def fetchall(self):
            return self.rows

    conn = Connection()
    assert checker.managed_instance(conn, "office", "business") == "12345"
    with pytest.raises(checker.DatabaseCheckError):
        checker.managed_instance(conn, "office", "communication")
    with pytest.raises(checker.DatabaseCheckError):
        checker.managed_instance(conn, "other", "business")
    conn.rows = []
    assert checker.managed_instance(conn, "office", "business") is None


def test_local_template_pg_ready_and_worker_retry(host, tmp_path, monkeypatch):
    local = importlib.import_module("local_config")
    manage = importlib.import_module("manage")
    monkeypatch.setattr(manage, "STATE", tmp_path)
    monkeypatch.setattr(manage, "BUNDLE", tmp_path)
    path = tmp_path / "config/site.env"
    text = (OFFLINE / "config/site.env.template").read_text()
    text = text.replace("# DB_PASSWORD=", "DB_PASSWORD=business-secret")
    text = text.replace("# IM_DB_PASSWORD=", "IM_DB_PASSWORD=im-secret")
    path.write_text(text)
    path.chmod(0o600)
    local.prepare(tmp_path, str(tmp_path))
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("HOST_DATA", str(data))
    images = {kind: {"ref": "test:" + kind} for kind in ("pg", "app", "im", "edge")}
    (tmp_path / "manifest.json").write_text(json.dumps({"images": images}))
    fixed = "pg,communication,control,web,edge"

    def run(action, roles=fixed):
        monkeypatch.setattr(sys, "argv", ["manage", action, roles, "worker-a", str(tmp_path), "42"])
        manage.main()

    run("render")
    pg = data / "pg/data"
    (pg / "global").mkdir()
    (pg / "PG_VERSION").write_text("17")
    (pg / "global/pg_control").write_bytes(b"12345678")
    run("pg-ready")
    run("complete")
    assert json.loads((tmp_path / "storage.json").read_text())["pg"] == "17:3132333435363738"
    services = manage.yaml.safe_load((tmp_path / "docker-compose.yml").read_bytes())["services"]
    pg_env = services["pg-preflight"]["environment"]
    assert pg_env["MOSSWORK_DATABASE_URL_FILE"] == "/run/secrets/business-pg.url"
    assert pg_env["MOSSWORK_IM_DATABASE_URL_FILE"] == "/run/secrets/communication-pg.url"
    assert pg_env["MOSSWORK_OFFLINE_SITE"] == "office"
    saved = tmp_path / "secrets/worker.json"
    saved.write_text(
        json.dumps(
            {
                "identity": "w" * 64,
                "token": "worker-token",
                "public": "test",
                "im_endpoint": "10.0.1.158:8090",
                "public_url": "http://10.0.1.158:19180",
            }
        )
    )
    run("render", "worker")
    boot = (data / "worker-a/incarnation").read_text()
    local.prepare(tmp_path, str(tmp_path))
    run("render")
    run("complete")
    record = tmp_path / "installed.json"
    assert json.loads(record.read_bytes()) == fixed.split(",")
    assert (tmp_path / "pending-render.json").exists()
    run("render", "worker")
    run("complete", "worker")
    assert (data / "worker-a/incarnation").read_text() == boot
    assert json.loads(record.read_bytes()) == [*fixed.split(","), "worker-a"]
    assert not (tmp_path / "pending-render.json").exists()


def test_draft_can_be_corrected_before_render(host, tmp_path):
    local = importlib.import_module("local_config")
    path = tmp_path / "config/site.env"
    path.write_text("SITE_ID=typo\nROLES=pg\n" + BUSINESS + COMMUNICATION)
    path.chmod(0o600)
    local.prepare(tmp_path, str(tmp_path))
    path.write_text(
        "SITE_ID=office\nROLES=app\nAPP_IP=10.0.1.158\n" + REMOTE + BUSINESS + COMMUNICATION
    )
    local.prepare(tmp_path, str(tmp_path))
    data = json.loads((tmp_path / "secrets/local.json").read_bytes())
    assert data["identity_record"]["site"] == "office"
    assert data["targets"]["business"] == ["10.0.1.159", 19182, "business"]
    assert "pg" not in data and "business_init" not in data and data["admin"]
    assert "SITE_ID=office" in (tmp_path / ".env").read_text()


def test_real_password_starting_with_angle_bracket_survives_render(host, tmp_path):
    text = BUSINESS.replace("testing!/#$@", "<key #$@>") + COMMUNICATION.replace(
        "im-secret", "<unquoted"
    )
    _, services = host("pg", text)
    data = json.loads((tmp_path / "secrets/local.json").read_bytes())
    assert data["business_init"]["password"] == "<key #$@>"
    assert unquote(urlsplit(data["communication_pg"]["url"]).password) == "<unquoted"
    assert "<key" not in json.dumps(services)


@pytest.mark.parametrize("state", ["draft", "custom", "installed"])
def test_only_replace_unmodified_auto_cert_for_draft_address(host, tmp_path, state):
    local = importlib.import_module("local_config")
    path = tmp_path / "config/site.env"
    path.write_text(
        "SITE_ID=office\nROLES=app\nAPP_IP=10.0.1.158\n" + REMOTE + BUSINESS + COMMUNICATION
    )
    path.chmod(0o600)
    local.prepare(tmp_path, str(tmp_path))
    if state == "custom":
        (tmp_path / "tls/control-ca.pem").write_text("updated externally")
    elif state == "installed":
        (tmp_path / "installed.json").write_text('["control","communication","web","edge"]')
    files = list((tmp_path / "tls").glob("*.pem"))
    before = [file.read_bytes() for file in files]
    path.write_text(path.read_text().replace("10.0.1.158", "10.0.1.160"))
    if state == "draft":
        local.prepare(tmp_path, str(tmp_path))
        assert [file.read_bytes() for file in files] != before
        assert "WORKER_JOIN_URL=https://10.0.1.160:19181" in (tmp_path / ".env").read_text()
    else:
        with pytest.raises(ValueError, match="certificate SAN"):
            local.prepare(tmp_path, str(tmp_path))
        assert [file.read_bytes() for file in files] == before


@pytest.mark.parametrize(
    "marker",
    [
        "installed.json",
        "pending-render.json",
        "storage.json",
        ".installed",
        "data/.moss-site",
        "secrets/worker-pending.json",
        "secrets/worker.json",
    ],
)
def test_identity_locked_after_install_or_enrollment(host, tmp_path, marker):
    local = importlib.import_module("local_config")
    path = tmp_path / "config/site.env"
    path.write_text("SITE_ID=office\nROLES=pg\n" + BUSINESS + COMMUNICATION)
    path.chmod(0o600)
    local.prepare(tmp_path, str(tmp_path))
    lock = tmp_path / marker
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.touch()
    path.write_text(path.read_text().replace("office", "other"))
    with pytest.raises(ValueError, match="更换站点"):
        local.prepare(tmp_path, str(tmp_path))
    assert "SITE_ID=office" in (tmp_path / ".env").read_text()


@pytest.mark.parametrize("field", ["DB_USER", "DB_PASSWORD", "IM_DB_USER", "IM_DB_PASSWORD"])
def test_pg_credentials_locked_before_writing_anything(host, tmp_path, field):
    local = importlib.import_module("local_config")
    host("pg", BUSINESS + COMMUNICATION)
    (tmp_path / "pending-render.json").write_text('["pg"]')
    protected = [tmp_path / name for name in ("secrets/local.json", ".env", "site.fingerprint")]
    before = [path.read_bytes() for path in protected]
    path = tmp_path / "config/site.env"
    path.write_text(
        "\n".join(
            f"{field}=private_change" if line.startswith(field + "=") else line
            for line in path.read_text().splitlines()
        )
    )
    with pytest.raises(ValueError, match=field) as error:
        local.prepare(tmp_path, str(tmp_path))
    assert "private_change" not in str(error.value)
    assert [path.read_bytes() for path in protected] == before


@pytest.mark.parametrize(
    "change",
    [
        "WORKER_IP=10.0.1.30",
        "WORKER_PORT=19188",
        "SANDBOX_SLOTS=4",
        "SANDBOX_CPUS=2",
        "MOSSWORK_SANDBOX_NETWORK=bridge",
    ],
)
def test_running_worker_changes_rejected_before_writes(host, tmp_path, monkeypatch, change):
    text = "WORKER_IP=10.0.1.29\nWORKER_ID=worker-a\nWORKER_JOIN_URL=http://10.0.1.158:19181\n"
    host("worker", text + BUSINESS + REMOTE, join=True)
    monkeypatch.setenv("LIVE_WORKER", "1")
    local = importlib.import_module("local_config")
    local.prepare(tmp_path, str(tmp_path))
    protected = [tmp_path / name for name in ("secrets/local.json", ".env", "secrets/worker.json")]
    before = [path.read_bytes() for path in protected]
    path = tmp_path / "config/site.env"
    key = change.split("=")[0]
    lines = [line for line in path.read_text().splitlines() if not line.startswith(key + "=")]
    path.write_text("\n".join([*lines, change]))
    with pytest.raises(ValueError, match="stop.sh --role worker"):
        local.prepare(tmp_path, str(tmp_path))
    assert [path.read_bytes() for path in protected] == before


def test_bom_and_inline_comments_preserve_quoted_and_embedded_hashes(host, tmp_path):
    local = importlib.import_module("local_config")
    path = tmp_path / "config/site.env"
    path.write_text(
        "\ufeffSITE_ID=office # site\nROLES='pg'  # role\nDB_PASSWORD='one # two' # note\nIM_DB_PASSWORD=three#four # note\n"
    )
    path.chmod(0o600)
    assert local.read_fields(path) == {
        "SITE_ID": "office",
        "ROLES": "pg",
        "DB_PASSWORD": "one # two",
        "IM_DB_PASSWORD": "three#four",
    }
    path.write_text("SITE_ID=office\nDB_PASSWROD=hidden")
    with pytest.raises(ValueError, match="第 2 行.*DB_PASSWROD") as error:
        local.read_fields(path)
    assert "hidden" not in str(error.value)


@pytest.mark.parametrize("extra", [".", "..", "a/../b", "a/./b", "a//b"])
def test_reject_ambiguous_data_paths(host, tmp_path, extra):
    local = importlib.import_module("local_config")
    path = tmp_path / "config/site.env"
    path.write_text("SITE_ID=office\nROLES=pg\n" + BUSINESS + COMMUNICATION)
    path.chmod(0o600)
    with pytest.raises(ValueError, match="DATA_ROOT"):
        local.prepare(tmp_path, f"{tmp_path}/{extra}")
    assert not (tmp_path / ".env").exists()
    version = f"{tmp_path}/moss-server-v0.0.19+worker.abcdef0"
    local.prepare(tmp_path, version)
    assert local.config(tmp_path / ".env")["DATA_ROOT"] == f"{version}/data"
