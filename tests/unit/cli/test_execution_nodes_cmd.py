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


def test_worker_cli_localizes_refusals_without_internal_codes(monkeypatch):
    monkeypatch.setattr("octop.cli.commands.execution.open_cli_services", fake_open)
    monkeypatch.setenv("MOSSWORK_DYNAMIC_WORKERS", "1")
    monkeypatch.setenv("MOSSWORK_OFFLINE_SITE", "test-site")
    monkeypatch.setenv("MOSSWORK_WORKER_JOIN_URL", "https://edge.example")
    monkeypatch.setenv("MOSSWORK_RUNTIME_GRANT_PRIVATE_KEY_FILE", "grant.pem")

    def refuse(site, node):
        raise ValueError("worker_shard_migration_required")

    monkeypatch.setattr(FakeServices.execution_repo, "remove_worker", refuse, raising=False)
    for locale, expected in [("zh", "员工分片"), ("en", "routing for other employees")]:
        monkeypatch.setattr(
            "octop.cli.commands.execution.resolve_cli_locale", lambda *, migrate, lang=locale: lang
        )
        result = CliRunner().invoke(cli, ["execution", "remove-worker", "--node", "worker-a"])
        assert result.exit_code == 1
        assert expected in result.output
        assert "worker_shard_migration_required" not in result.output


def test_worker_errors_have_actionable_localized_messages(monkeypatch):
    from octop.cli.commands.execution import _worker_error

    reasons = (
        "worker_site_or_version_mismatch",
        "signed_worker_resources_required",
        "workspace_migration_required",
        "worker_identity_conflict",
        "invalid_worker_name",
        "invalid_worker_address",
        "invalid_worker_topology",
        "worker_topology_mismatch",
        "worker_reconfiguration_required",
        "invalid_worker_resources",
        "invalid_execution_limits",
        "sandbox_memory_exhausted",
        "execution_capacity_exceeded",
        "execution_payload_too_large",
        "worker_join_code_expired",
        "MOSSWORK_WORKER_URLS must map node IDs to fixed HTTP origins",
        "workers must have distinct origins",
    )
    for locale in ("zh", "en"):
        monkeypatch.setattr(
            "octop.cli.commands.execution.resolve_cli_locale", lambda *, migrate, lang=locale: lang
        )
        fallback = str(_worker_error(ValueError("unknown-private-input")))
        assert "unknown-private-input" not in fallback
        for reason in reasons:
            message = str(_worker_error(ValueError(f"{reason}: do-not-print")))
            assert message != fallback and "do-not-print" not in message and reason not in message
