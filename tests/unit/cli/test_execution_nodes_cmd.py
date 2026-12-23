"""`mosswork execution nodes` honors the global --json flag."""

from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager

from click.testing import CliRunner

from octop.cli.main import cli

ROWS = [
    {
        "node_id": "worker-a",
        "address": "10.0.1.29:19186",
        "role": "worker",
        "state": "active",
        "incarnation": 1,
        "lease_until": None,
    }
]


class FakeServices:
    class execution_repo:
        @staticmethod
        def nodes():
            return ROWS


@contextmanager
def fake_open(*args, **kwargs):
    yield FakeServices()


def test_global_json_flag_outputs_json_for_execution_nodes(monkeypatch):
    monkeypatch.setattr("octop.cli.commands.execution.open_cli_services", fake_open)
    result = CliRunner().invoke(cli, ["--json", "execution", "nodes"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == ROWS


def test_command_json_flag_still_outputs_json(monkeypatch):
    monkeypatch.setattr("octop.cli.commands.execution.open_cli_services", fake_open)
    result = CliRunner().invoke(cli, ["execution", "nodes", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == ROWS


def test_table_output_without_json_flags(monkeypatch):
    monkeypatch.setattr("octop.cli.commands.execution.open_cli_services", fake_open)
    result = CliRunner().invoke(cli, ["execution", "nodes"])
    assert result.exit_code == 0, result.output
    assert "worker-a" in result.output and "10.0.1.29:19186" in result.output
    assert not result.output.lstrip().startswith("[")


def test_join_code_requires_dynamic_control_and_persists_only_digest(monkeypatch, tmp_path):
    monkeypatch.setenv("MOSSWORK_HOME", str(tmp_path))
    monkeypatch.setattr("octop.cli.commands.execution.open_cli_services", fake_open)
    monkeypatch.delenv("MOSSWORK_DYNAMIC_WORKERS", raising=False)
    command = ["execution", "join-code"]
    assert CliRunner().invoke(cli, command).exit_code != 0
    monkeypatch.setenv("MOSSWORK_DYNAMIC_WORKERS", "1")
    monkeypatch.setenv("MOSSWORK_OFFLINE_SITE", "test-site")
    monkeypatch.setenv("MOSSWORK_WORKER_JOIN_URL", "https://edge.example")
    monkeypatch.setenv("MOSSWORK_RUNTIME_GRANT_PRIVATE_KEY_FILE", str(tmp_path / "grant.pem"))
    stored = []

    def issue(site, digest):
        stored.append((site, digest))
        return 123456

    monkeypatch.setattr(FakeServices.execution_repo, "issue_join_code", issue, raising=False)
    result = CliRunner().invoke(cli, command)
    assert result.exit_code == 0, result.output
    output = json.loads(result.output)
    assert output["url"] == "https://edge.example" and output["expires_at"] == 123456
    assert stored == [("test-site", hashlib.sha256(output["code"].encode()).hexdigest())]
    revoked = []
    removed = []
    monkeypatch.setattr(
        FakeServices.execution_repo,
        "revoke_join_code",
        lambda site, digest: revoked.append((site, digest)),
        raising=False,
    )
    monkeypatch.setattr(
        FakeServices.execution_repo,
        "remove_worker",
        lambda site, node: removed.append((site, node)),
        raising=False,
    )
    revoked_code = CliRunner().invoke(
        cli, ["execution", "revoke-join-code"], input=output["code"] + "\n"
    )
    assert revoked_code.exit_code == 0 and revoked == stored
    assert output["code"] not in revoked_code.output
    retired = CliRunner().invoke(cli, ["execution", "remove-worker", "--node", "worker-a"])
    assert retired.exit_code == 0 and removed == [("test-site", "worker-a")]
    blocked = CliRunner().invoke(
        cli, ["execution", "add-worker", "--node", "worker-a", "--origin", "http://10.0.1.29:19186"]
    )
    assert blocked.exit_code != 0 and "join-code" in blocked.output
    display = CliRunner().invoke(cli, [*command, "--display"])
    assert display.exit_code == 0
    assert "WORKER_JOIN_URL=https://edge.example" in display.output
    assert "加入码  " in display.output
