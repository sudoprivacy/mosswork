"""Exercise upgraded hosts with signed enrollment archives and a substitute Control."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from octop import __version__

OFFLINE = Path(__file__).resolve().parents[3] / "docker/enterprise/offline"


@pytest.fixture
def host(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(OFFLINE))
    import legacy_config as legacy
    import provisioning
    import worker_join

    def atomic(path, content, *args):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    def response(site, url, key, body, action):
        return {"node": body["node"], "site": body["site"]}

    exchange = Mock(side_effect=response)
    operator = tmp_path / "config/site.env"
    issued = tmp_path / ".runtime/issued.env"
    effective = tmp_path / ".runtime/.env"
    monkeypatch.setattr(provisioning, "STATE", tmp_path)
    monkeypatch.setattr(legacy, "STATE", tmp_path)
    monkeypatch.setattr(legacy, "OPERATOR", operator)
    monkeypatch.setattr(legacy, "atomic", atomic)
    monkeypatch.setattr(provisioning, "atomic", atomic)
    monkeypatch.setattr(legacy, "exchange", exchange)
    monkeypatch.setattr(worker_join.psycopg, "connect", Mock(side_effect=AssertionError))
    monkeypatch.setenv("LIVE_WORKERS", "")
    monkeypatch.delenv("VALIDATE_ONLY", raising=False)
    workers = [
        {"id": "one", "ip": "10.1.2.4", "port": 9001, "slots": 2},
        {"id": "two", "ip": "10.1.2.4", "port": 9002, "slots": 3},
    ]
    data = (
        "SITE_ID=office\nDATA_ROOT=/data/site\nPG_ENDPOINT=10.1.2.3:5432\n"
        "WEB_ENDPOINT=10.1.2.3:9101\nCONTROL_ENDPOINT=10.1.2.3:9102\n"
        "IM_ENDPOINT=10.1.2.3:9103\nEDGE_IP=10.1.2.3\n"
        "PUBLIC_URL=http://10.1.2.3:9104\nCONTROL_URL=http://10.1.2.3:9105\n"
        f"WORKERS='{json.dumps(workers)}'\n"
    ).encode()
    atomic(issued, data)
    atomic(effective, data)
    settings = provisioning.config(issued)
    provisioning.issue(settings, "prepare", None)
    atomic(tmp_path / ".dynamic-workers", b"1\n")

    def install(*targets):
        atomic(tmp_path / "installed.json", json.dumps(targets).encode())
        materials = [provisioning.material(settings, target) for target in targets]
        atomic(operator, legacy.legacy_config(settings, targets, materials))

    install("one")
    return SimpleNamespace(
        install=install,
        run=legacy.main,
        legacy=legacy,
        provisioning=provisioning,
        operator=operator,
        issued=issued,
        effective=effective,
        exchange=exchange,
        original=operator.read_bytes(),
        grant=provisioning.material(settings, "one"),
        site=tmp_path,
    )


def test_network_is_local_to_deployment_without_reissuing_workers(host):
    signed = host.issued.read_bytes()
    key = "MOSSWORK_SANDBOX_NETWORK"
    old = host.original.replace(b"MOSSWORK_SANDBOX_NETWORK=none\n", b"")
    for suffix, mode in [
        (b"", "none"),
        (b"MOSSWORK_SANDBOX_NETWORK= Bridge \n", "bridge"),
        (b"", "none"),
    ]:
        host.operator.write_bytes(old + suffix)
        for _ in range(2):
            host.run()
            assert host.provisioning.config(host.effective)[key] == mode
            assert host.issued.read_bytes() == signed
            assert b"WORKER_OVERRIDES" not in host.effective.read_bytes()
    host.exchange.assert_not_called()
    host.operator.write_bytes(old + b"MOSSWORK_SANDBOX_NETWORK=host\n")
    with pytest.raises(ValueError, match=key):
        host.legacy.apply(host.site, host.operator, set())


def test_web_pool_overlay_preserves_signed_routes_and_quota_overrides(host, monkeypatch):
    host.install("edge", "one")
    signed = host.issued.read_bytes()
    original = host.operator.read_bytes().replace(b"SANDBOX_SLOTS=2", b"SANDBOX_SLOTS=6")
    host.operator.write_bytes(original)
    host.run()
    old = host.effective.read_bytes()
    assert b"WORKER_OVERRIDES" in old
    monkeypatch.setenv("VALIDATE_ONLY", "1")
    host.operator.write_bytes(original + b"WEB_ENDPOINTS=10.1.2.3:9101,10.1.2.5:9101\n")
    host.run()
    settings = host.provisioning.config(host.effective)
    assert settings["WEB_ENDPOINTS"] == "10.1.2.3:9101,10.1.2.5:9101"
    host.provisioning.material(settings, "edge")
    assert host.issued.read_bytes() == signed
    host.operator.write_bytes(original)
    host.run()
    assert host.effective.read_bytes() == old


def test_issued_defaults_and_literal_password_need_no_control_or_database(host, monkeypatch):
    monkeypatch.setenv("LIVE_WORKERS", "one")
    password = host.grant["db"].encode()
    monkeypatch.setitem(host.grant, "db", " #'\"=word # ")
    monkeypatch.setattr(host.legacy, "material", lambda *args: host.grant)
    text = host.original.replace(password, host.grant["db"].encode())
    host.operator.write_bytes(text.replace(b"\n", b"\r\n"))
    host.run()
    assert host.effective.read_bytes() == host.issued.read_bytes()
    host.exchange.assert_not_called()
    host.operator.write_bytes(text.replace(b" # ", b" #"))
    with pytest.raises(SystemExit, match="DB_PASSWORD"):
        host.run()


@pytest.mark.parametrize("filename", [".env", "site.env"])
def test_first_fixed_role_start_imports_issued_env_and_defers_worker_changes(
    host, monkeypatch, filename
):
    data = host.issued.read_bytes()
    host.issued.rename(host.site / filename)
    host.effective.unlink()
    host.operator.write_bytes(host.original.replace(b"SANDBOX_SLOTS=2", b"SANDBOX_SLOTS=8"))
    monkeypatch.setenv("VALIDATE_ONLY", "1")
    host.run()
    assert host.issued.read_bytes() == host.effective.read_bytes() == data
    host.exchange.assert_not_called()
    monkeypatch.setenv("VALIDATE_ONLY", "0")
    host.run()
    active = host.effective.read_bytes()
    assert active.startswith(data) and b"WORKER_OVERRIDES=" in active
    monkeypatch.setenv("VALIDATE_ONLY", "1")
    host.operator.write_bytes(host.original)
    host.run()
    assert host.effective.read_bytes() == active
    host.exchange.assert_called_once()


def test_quota_change_uses_existing_token_and_restores_original_on_revert(host, monkeypatch):
    original = host.issued.read_bytes()
    host.operator.write_bytes(
        host.original.replace(b"SANDBOX_SLOTS=2", b"SANDBOX_SLOTS=5")
        .replace(b"TASKS_PER_SANDBOX=1", b"TASKS_PER_SANDBOX=3")
        .replace(b"SANDBOX_MEMORY=256m", b"SANDBOX_MEMORY=512M")
        + b"SANDBOX_CPUS=0.5\nSANDBOX_PIDS_LIMIT=200\n"
    )
    monkeypatch.setenv("LIVE_WORKERS", "one")
    with pytest.raises(SystemExit, match="先停止"):
        host.run()
    host.exchange.assert_not_called()
    monkeypatch.setenv("LIVE_WORKERS", "two")
    host.run()
    _, url, token, body, action = host.exchange.call_args.args
    assert (url, token, action) == (host.grant["control"], host.grant["token"], "configure")
    assert body == {
        "node": "one",
        "site": "office",
        "origin": "http://10.1.2.4:9001",
        "version": __version__,
        "resources": {
            "sandbox_slots": 5,
            "tasks_per_sandbox": 3,
            "sandbox_memory": "512m",
            "sandbox_cpus": 0.5,
            "sandbox_pids_limit": 200,
        },
    }
    assert host.issued.read_bytes() == original
    assert token.encode() not in host.effective.read_bytes()
    settings = host.provisioning.config(host.effective)
    signed = host.provisioning.material(settings, "one")["worker"]
    assert signed["slots"] == 2
    effective = host.legacy.effective_worker(settings, "one", signed)
    assert effective["slots"] == effective["sandbox_slots"] == 5
    import render

    monkeypatch.setattr(render, "atomic", host.legacy.atomic)
    monkeypatch.setattr(render.os, "chown", Mock(), raising=False)
    model = render.render(
        settings, ["one"], host.site / "data", OFFLINE, {"app": {"ref": "test"}}, "1"
    )
    env = model["services"]["one"]["environment"]
    assert env["MOSSWORK_NODE_CAPACITY"] == "15"
    assert env["MOSSWORK_NODE_SANDBOX_SLOTS"] == "5"
    assert env["MOSSWORK_NODE_TASKS_PER_SANDBOX"] == "3"
    assert env["MOSSWORK_NODE_SANDBOX_MEMORY"] == "512m"
    assert env["MOSSWORK_NODE_SANDBOX_NANO_CPUS"] == "500000000"
    assert env["MOSSWORK_NODE_SANDBOX_PIDS_LIMIT"] == "200"
    monkeypatch.setenv("LIVE_WORKERS", "one")
    host.run()
    assert host.exchange.call_count == 1
    monkeypatch.setenv("LIVE_WORKERS", "")
    host.operator.write_bytes(host.original)
    host.run()
    assert host.exchange.call_count == 2
    assert host.exchange.call_args.args[3]["resources"]["sandbox_slots"] == 2
    assert host.effective.read_bytes() == original


@pytest.mark.parametrize(
    "edit, expected",
    [
        (b"SITE_ID=other", "SITE_ID"),
        (b"WORKER_ID=two", "WORKER_ID"),
        (b"WORKER_IP=10.1.2.5", "WORKER_IP"),
        (b"WORKER_JOIN_URL=http://10.1.2.8", "WORKER_JOIN_URL"),
        (b"DB_PASSWORD=secret-replacement", "DB_PASSWORD"),
        (b"DB_PORT=5678", "DB_PORT"),
        (b"SANDBOX_SLOTS=0", "沙箱配额"),
        (b"SANDBOX_MEMORY=1m", "沙箱配额"),
        (b"SANDBOX_CPUS=nan", "沙箱配额"),
        (b"SANDBOX_PIDS_LIMIT=0", "沙箱配额"),
        (b"UNRECOGNIZED=secret-replacement", "未知字段"),
    ],
)
def test_invalid_operator_edits_never_reach_control(host, edit, expected):
    prefix = edit.split(b"=")[0] + b"="
    lines = [line for line in host.original.splitlines() if not line.startswith(prefix)]
    host.operator.write_bytes(b"\n".join([*lines, edit]))
    with pytest.raises(SystemExit, match=expected) as exc:
        host.run()
    assert "secret-replacement" not in str(exc.value)
    host.exchange.assert_not_called()
    assert host.effective.read_bytes() == host.issued.read_bytes()


def test_duplicate_fields_abort_and_omitted_container_limit_defaults_to_30(host):
    host.operator.write_bytes(host.original + b"DB_PASSWORD=repeated\n")
    with pytest.raises(SystemExit, match="重复字段 DB_PASSWORD"):
        host.run()
    host.operator.write_bytes(host.original.replace(b"SANDBOX_SLOTS=2\n", b""))
    host.run()
    assert host.exchange.call_args.args[3]["resources"]["sandbox_slots"] == 30


def test_configure_uses_private_ca_from_grant_only_during_exchange(host):
    def exchange(site, *args):
        assert (site / "tls/control-ca.pem").read_bytes() == b"signed-control-ca"
        return {"node": "one", "site": "office"}

    host.exchange.side_effect = exchange
    grant = {**host.grant, "control": "https://control.example", "ca": "signed-control-ca"}
    host.legacy.configure(grant, host.legacy.quotas(grant["worker"]))
    assert not host.exchange.call_args.args[0].exists()


def test_multi_worker_host_uses_conversion_order_after_incremental_install(host, monkeypatch):
    host.install("communication", "control", "one", "two")
    (host.site / "installed.json").write_text('["control","two","one","communication"]')
    original = host.operator.read_bytes()
    assert b"WORKER_IDS=one,two" in original
    host.operator.write_bytes(
        original.replace(b"WORKER_2_SANDBOX_SLOTS=3", b"WORKER_2_SANDBOX_SLOTS=4")
    )
    monkeypatch.setenv("LIVE_WORKERS", "one")
    host.run()
    assert host.exchange.call_count == 1
    assert host.exchange.call_args.args[3]["node"] == "two"
    settings = host.provisioning.config(host.effective)
    for name, slots in {"one": 2, "two": 4}.items():
        entry = host.provisioning.material(settings, name)["worker"]
        assert host.legacy.effective_worker(settings, name, entry)["sandbox_slots"] == slots
    host.provisioning.material(settings, "control")


def test_fixed_host_cannot_override_remote_worker(host):
    host.install("control")
    host.run()
    host.operator.write_bytes(host.operator.read_bytes() + b"SANDBOX_SLOTS=8\n")
    with pytest.raises(SystemExit, match="未知字段"):
        host.run()
    host.exchange.assert_not_called()


@pytest.mark.parametrize(
    "failure", [TimeoutError("secret-replacement"), {"node": "other", "site": "office"}]
)
def test_interrupted_configure_reconciles_even_if_operator_reverts(host, failure):
    host.operator.write_bytes(host.original.replace(b"SANDBOX_SLOTS=2", b"SANDBOX_SLOTS=8"))
    host.exchange.side_effect = [failure, {"node": "one", "site": "office"}]
    with pytest.raises(SystemExit) as exc:
        host.run()
    assert "secret-replacement" not in str(exc.value)
    assert host.effective.read_bytes() == host.issued.read_bytes()
    host.operator.write_bytes(host.original)
    host.run()
    host.run()
    assert host.exchange.call_count == 2
    assert host.exchange.call_args.args[3]["resources"]["sandbox_slots"] == 2
    assert host.effective.read_bytes() == host.issued.read_bytes()


def test_tampered_archive_blocks_quota_adjustment(host):
    archive = host.site / "enrollment/outbox/one.tar"
    archive.write_bytes(
        archive.read_bytes().replace(host.grant["token"].encode(), b"x" * len(host.grant["token"]))
    )
    host.operator.write_bytes(host.original.replace(b"SANDBOX_SLOTS=2", b"SANDBOX_SLOTS=8"))
    with pytest.raises(SystemExit, match="签发材料"):
        host.run()
    host.exchange.assert_not_called()


def test_runtime_overrides_cannot_replace_worker_identity(host):
    settings = host.provisioning.config(host.issued)
    entry = settings["WORKERS"]["one"]
    resources = host.legacy.quotas(entry)
    settings["WORKER_OVERRIDES"] = json.dumps({"one": {**resources, "ip": "10.1.2.8"}})
    with pytest.raises(ValueError, match="配额记录"):
        host.legacy.effective_worker(settings, "one", entry)
