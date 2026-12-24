"""Exercise Worker enrollment against local substitutes for PG and Edge."""

import hashlib
import io
import json
import ssl
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from octop import __version__
from octop.api.control import WorkerConfiguration, WorkerJoin, WorkerMaterial

OFFLINE = Path(__file__).resolve().parents[3] / "docker/enterprise/offline"
CODE = "temporary-code-for-registration-" + "a" * 20
URL = "https://edge.example:19181"
RESULT = WorkerMaterial(
    site="demo",
    node="worker-a",
    identity="test-im-identity",
    public="test-grant-public-key",
    im_endpoint="10.0.1.158:19185",
    public_url="https://office.example",
).model_dump()


@pytest.fixture
def worker(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(OFFLINE))
    import provisioning
    import worker_join as join

    entry = provisioning.normalize_worker(
        {"id": "worker-a", "ip": "10.0.1.29", "port": 19186, "slots": 2}
    )
    settings = {
        "SITE_ID": "demo",
        "WORKER_ID": "worker-a",
        "WORKERS": {"worker-a": entry},
        "WORKER_JOIN_URL": URL,
    }
    monkeypatch.setattr(join, "config", lambda path: settings)
    monkeypatch.setattr(join, "atomic", lambda path, data: path.write_bytes(data))
    state = tmp_path / "secrets"
    state.mkdir()
    local = {"binding": "fingerprint", "business_pg": {"url": "test-business-url"}}
    (state / "local.json").write_text(json.dumps(local))
    db = MagicMock()
    db.__enter__.return_value = db
    rows = {
        "mosswork_offline_binding": "fingerprint",
        "offline_site": "demo",
        "execution.dynamic_site": "demo",
    }

    def execute(query, params=()):
        if params:
            assert params == ("execution.enrollment.worker-a",)
            return SimpleNamespace(
                fetchone=lambda: (rows[params[0]],) if params[0] in rows else None
            )
        if "to_regclass" in query:
            table = "mosswork_offline_binding"
            return SimpleNamespace(fetchone=lambda: (table if table in rows else None,))
        key = next((key for key in rows if key in query), None)
        if key is None:
            assert "execution.legacy_upgrade" in query or "execution.dynamic_site" in query
        return SimpleNamespace(fetchone=lambda: (rows[key],) if key else None)

    db.execute.side_effect = execute
    monkeypatch.setattr(join.psycopg, "connect", MagicMock(return_value=db))
    edge = MagicMock()
    response = edge.getresponse.return_value
    response.status = 200
    response.read.return_value = json.dumps(RESULT).encode()
    monkeypatch.setattr(join.http.client, "HTTPSConnection", MagicMock(return_value=edge))
    monkeypatch.setattr(join.http.client, "HTTPConnection", MagicMock(side_effect=AssertionError))
    return SimpleNamespace(
        join=join,
        site=tmp_path,
        entry=entry,
        edge=edge,
        db=db,
        rows=rows,
        saved=state / "worker.json",
        pending=state / "worker-pending.json",
    )


def test_join_normalizes_legacy_slots_and_resumes_without_new_code(worker, capsys):
    assert worker.entry["slots"] == 2
    worker.join.enroll(worker.site, "remote", io.StringIO(CODE + "\n"))
    method, path, body, headers = worker.edge.request.call_args.args
    assert (method, path) == ("POST", "/_cluster/worker/join")
    assert headers["Authorization"] == "Bearer " + CODE
    request = WorkerJoin.model_validate_json(body)
    assert request.origin == "http://10.0.1.29:19186"
    assert request.version == __version__
    assert request.resources == {
        "sandbox_slots": 2,
        "tasks_per_sandbox": 1,
        "sandbox_memory": "256m",
        "sandbox_cpus": 1,
        "sandbox_pids_limit": 128,
    }
    saved = json.loads(worker.saved.read_bytes())
    assert all(saved[key] == value for key, value in RESULT.items())
    assert saved["token"] == request.token and CODE not in worker.saved.read_text()
    assert b"test-business-url" not in body and not worker.pending.exists()
    worker.rows["execution.enrollment.worker-a"] = json.dumps(
        {"digest": hashlib.sha256(request.token.encode()).hexdigest()}
    )
    worker.join.enroll(worker.site, "resume", io.StringIO())
    assert worker.edge.request.call_count == 1
    worker.entry["port"] = 19187
    worker.join.enroll(worker.site, "resume", io.StringIO())
    _, path, body, headers = worker.edge.request.call_args.args
    assert path == "/_cluster/worker/configure"
    assert headers["Authorization"] == "Bearer " + request.token
    assert WorkerConfiguration.model_validate_json(body).origin == "http://10.0.1.29:19187"
    assert json.loads(worker.saved.read_bytes())["token"] == request.token
    logs = "".join(capsys.readouterr())
    assert all(secret not in logs for secret in (CODE, request.token, RESULT["identity"]))


@pytest.mark.parametrize("digest", [None, "", "c" * 64])
def test_resume_refuses_removed_or_rotated_identity_even_without_changes(worker, digest):
    worker.join.enroll(worker.site, "remote", io.StringIO(CODE))
    if digest is not None:
        worker.rows["execution.enrollment.worker-a"] = json.dumps({"digest": digest})
    with pytest.raises(ValueError, match="身份已失效"):
        worker.join.enroll(worker.site, "resume", io.StringIO())
    assert worker.edge.request.call_count == 1


@pytest.mark.parametrize(
    "field", ["offline_site", "execution.dynamic_site", "mosswork_offline_binding"]
)
def test_worker_refuses_wrong_database_before_using_code(worker, field):
    worker.rows[field] = "different"
    stream = io.StringIO(CODE)
    with pytest.raises(ValueError, match="业务库站点"):
        worker.join.enroll(worker.site, "remote", stream)
    assert stream.tell() == 0
    worker.edge.request.assert_not_called()
    assert not worker.pending.exists() and not worker.saved.exists()


@pytest.mark.parametrize("fingerprint", ["old-site-fingerprint", None])
@pytest.mark.parametrize("resume", [False, True])
def test_upgraded_worker_uses_exact_previous_binding(worker, fingerprint, resume, monkeypatch):
    import local_config
    import provisioning
    import render

    worker.rows["execution.legacy_upgrade"] = json.dumps(
        {"site": "demo", "business_binding": fingerprint}
    )
    if fingerprint is None:
        del worker.rows["mosswork_offline_binding"]
    else:
        worker.rows["mosswork_offline_binding"] = fingerprint
    worker.join.enroll(worker.site, "remote", io.StringIO(CODE))
    sql = [call.args[0] for call in worker.db.execute.call_args_list]
    assert "offline_site" in sql[0] and "execution.dynamic_site" in sql[1]
    assert "execution.legacy_upgrade" in sql[2] and "to_regclass" in sql[3]
    assert any("SELECT fingerprint" in query for query in sql) == (fingerprint is not None)
    saved = json.loads(worker.saved.read_bytes())
    assert saved["business_binding"] == fingerprint
    if resume:
        # Workers enrolled before the runtime fix have no stored binding.
        del saved["business_binding"]
        worker.saved.write_text(json.dumps(saved))
        worker.rows["execution.enrollment.worker-a"] = json.dumps(
            {"digest": hashlib.sha256(saved["token"].encode()).hexdigest()}
        )
        worker.join.enroll(worker.site, "resume", io.StringIO())
        worker.edge.request.assert_called_once()
        assert json.loads(worker.saved.read_bytes()) == {**saved, "business_binding": fingerprint}

    settings = worker.join.config(worker.site / ".env")
    settings.update(LOCAL_CONFIG="1", PG_MODE="customer", CONTROL_URL=URL, EDGE_IP="10.0.1.158")
    local = worker.site / "secrets/local.json"
    data = json.loads(local.read_bytes())
    data.update(volume_id="volume", identity_record={"site": "demo", "roles": ["worker"]})
    local.write_text(json.dumps(data))
    (worker.site / "site.fingerprint").write_text("volume")
    monkeypatch.setattr(provisioning, "STATE", worker.site)
    monkeypatch.setattr(render, "atomic", MagicMock())
    material = local_config.local_material(worker.site, settings, "worker-a")
    env, _ = render.pg_connection(settings, material, worker.site / "secrets", "business")
    if fingerprint is None:
        assert "MOSSWORK_OFFLINE_PG_FINGERPRINT" not in env
    else:
        assert env["MOSSWORK_OFFLINE_PG_FINGERPRINT"] == fingerprint


@pytest.mark.parametrize(
    "record,table_exists",
    [
        ({"site": "other", "business_binding": "fingerprint"}, True),
        ({"site": "demo", "business_binding": "other"}, True),
        ({"site": "demo", "business_binding": None}, True),
        ({"site": "demo", "business_binding": "fingerprint"}, False),
        ({"site": "demo"}, False),
    ],
)
def test_legacy_metadata_cannot_relax_binding_checks(worker, record, table_exists):
    worker.rows["execution.legacy_upgrade"] = json.dumps(record)
    if not table_exists:
        del worker.rows["mosswork_offline_binding"]
    stream = io.StringIO(CODE)
    with pytest.raises(ValueError, match="业务库站点"):
        worker.join.enroll(worker.site, "remote", stream)
    assert stream.tell() == 0
    assert not worker.pending.exists()
    worker.edge.request.assert_not_called()


def test_worker_preserves_configured_database_url_without_connection_fallback(worker):
    path = worker.site / "secrets/local.json"
    local = json.loads(path.read_bytes())
    url = "postgresql://demo.example/app?sslmode=verify-full"
    local["worker_pg"] = {"url": url}
    path.write_text(json.dumps(local))
    worker.join.enroll(worker.site, "remote", io.StringIO(CODE))
    worker.join.psycopg.connect.assert_called_once_with(url, connect_timeout=8)


def test_worker_cli_does_not_echo_untrusted_value_errors(worker, monkeypatch):
    monkeypatch.setattr(worker.join.sys, "argv", ["worker_join.py", "remote"])
    monkeypatch.setattr(worker.join, "STATE", worker.site)
    worker.join.psycopg.connect.side_effect = ValueError("invalid URL: " + CODE)
    with pytest.raises(SystemExit) as error:
        worker.join.main()
    assert CODE not in str(error.value)
    worker.edge.request.assert_not_called()


def test_local_code_must_match_configured_edge(worker):
    issued = {"site": "demo", "code": CODE, "url": "https://wrong.example", "expires_at": 2000}
    with pytest.raises(ValueError, match="节点地址"):
        worker.join.enroll(worker.site, "local", io.StringIO(json.dumps(issued)))
    worker.edge.request.assert_not_called()
    assert not worker.pending.exists()


def test_lost_response_reuses_pending_credentials_and_never_persists_code(worker, capsys):
    response = worker.edge.getresponse.return_value
    worker.edge.getresponse.side_effect = [TimeoutError(), response]
    with pytest.raises(TimeoutError):
        worker.join.enroll(worker.site, "remote", io.StringIO(CODE))
    assert not worker.saved.exists()
    pending = json.loads(worker.pending.read_bytes())
    assert set(pending) == {"request_id", "token"} and CODE not in worker.pending.read_text()
    worker.join.enroll(worker.site, "remote", io.StringIO(CODE))
    first, retry = worker.edge.request.call_args_list
    assert first.args == retry.args
    assert json.loads(worker.saved.read_bytes())["token"] == pending["token"]
    assert not worker.pending.exists()
    assert CODE not in "".join(capsys.readouterr())


def test_wrong_response_identity_is_not_applied(worker):
    worker.edge.getresponse.return_value.read.return_value = json.dumps(
        {**RESULT, "node": "worker-other"}
    ).encode()
    with pytest.raises(ValueError, match="返回身份"):
        worker.join.enroll(worker.site, "remote", io.StringIO(CODE))
    assert worker.pending.exists() and not worker.saved.exists()


def test_rejected_join_does_not_echo_code_or_response(worker, capsys):
    response = worker.edge.getresponse.return_value
    response.status = 403
    response.read.return_value = CODE.encode()
    with pytest.raises(ValueError, match="HTTP 403") as exc:
        worker.join.enroll(worker.site, "remote", io.StringIO(CODE))
    response.read.assert_not_called()
    assert CODE not in str(exc.value) + "".join(capsys.readouterr())


def test_certificate_error_never_retries_over_http(worker):
    worker.edge.request.side_effect = ssl.SSLCertVerificationError()
    with pytest.raises(ssl.SSLCertVerificationError):
        worker.join.enroll(worker.site, "remote", io.StringIO(CODE))
    worker.join.http.client.HTTPConnection.assert_not_called()
    worker.edge.close.assert_called_once()
    assert not worker.saved.exists()


def test_rate_limited_worker_preserves_request(worker):
    worker.edge.getresponse.return_value.status = 429
    with pytest.raises(ValueError, match="请稍后重试"):
        worker.join.enroll(worker.site, "remote", io.StringIO(CODE))
    assert worker.pending.exists() and not worker.saved.exists()


def test_edge_only_limits_dynamic_enrollment(worker, monkeypatch):
    import render

    output = []
    monkeypatch.setattr(
        render, "atomic", lambda path, content, mode: output.append(content.decode())
    )
    settings = {
        "DYNAMIC_WORKERS": "1",
        "CONTROL_URL": "http://10.0.1.158:19181",
        "PUBLIC_URL": "http://10.0.1.158:19180",
        "WEB_ENDPOINT": "10.0.1.158:19182",
        "CONTROL_ENDPOINT": "10.0.1.158:19183",
    }
    render.proxy(settings, worker.site)
    config = output[-1]
    assert "limit_req_zone $binary_remote_addr" in config
    for action in ("join", "configure"):
        location = config.split("location = /_cluster/worker/" + action + " {")[1].split("}")[0]
        assert "limit_req zone=worker_enrollment" in location
        assert "limit_req_status 429" in location
    assert "limit_req" not in config.split("location ^~ /_cluster/worker/ {")[1].split("}")[0]
    render.proxy({**settings, "DYNAMIC_WORKERS": "0", "WORKERS": {"w": worker.entry}}, worker.site)
    assert "limit_req" not in output[-1] and "deny all;" in output[-1]
