"""`mosswork execution nodes` honors the global --json flag."""

from __future__ import annotations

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
