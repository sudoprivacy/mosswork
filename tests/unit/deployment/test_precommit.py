"""Real staged Git candidates and processes exercise the publication dispatcher."""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

SOURCE = Path(__file__).resolve().parents[3]
SPEC = importlib.util.spec_from_file_location("mosswork_precommit", SOURCE / "tools/precommit.py")
assert SPEC is not None and SPEC.loader is not None
gate = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gate)


@pytest.fixture
def actual_tool_history(tmp_path, request):
    """Real Git/uv/checker processes with only the private command provider replaced.

    The production transport, proof engine and dispatcher guards are unchanged.
    UV_NO_SYNC makes the installed interpreter a read-only fixture dependency.
    """
    root = tmp_path / "tool history"
    root.mkdir()
    for name in dict.fromkeys(
        (
            "Makefile",
            "tools/test_gate.py",
            ".githooks/pre-commit",
            ".githooks/test-gate",
            *gate.TOOL_FILES,
        )
    ):
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(SOURCE / name, target)
    for path in (root / ".githooks").iterdir():
        path.chmod(0o755)
    path = root / "tools/precommit.py"
    text = path.read_text(encoding="utf-8")
    provider = next(
        node
        for node in ast.parse(text).body
        if isinstance(node, ast.FunctionDef) and node.name == "commands"
    )
    lines = text.splitlines(keepends=True)
    lines[provider.lineno - 1 : provider.end_lineno] = [
        "def commands(selected, changed=None):\n"
        f"    return [[{sys.executable!r}, '-m', 'unittest', 'discover', '-s', 'checks']] if selected == 'tools' else []\n"
    ]
    path.write_text("".join(lines), encoding="utf-8")
    actual = ast.parse(path.read_text(encoding="utf-8"))
    assert [
        ast.dump(node)
        for node in actual.body
        if not (isinstance(node, ast.FunctionDef) and node.name == "commands")
    ] == [
        ast.dump(node)
        for node in ast.parse(text).body
        if not (isinstance(node, ast.FunctionDef) and node.name == "commands")
    ]
    (root / "checks").mkdir()
    (root / "checks/test_case.py").write_text(
        "import os, unittest\nfrom pathlib import Path\n"
        "class Check(unittest.TestCase):\n"
        "    def test_actual_body(self):\n"
        "        with Path('.git/executions').open('a') as stream: stream.write('ran\\n')\n"
        "        self.assertNotEqual(os.environ.get('TOOLS_FIXTURE_FAIL'), '1')\n",
        encoding="utf-8",
    )
    (root / "pyproject.toml").write_text("[tool.fixture]\nprivate = true\n", encoding="utf-8")
    (root / ".gitignore").write_text("__pycache__/\n.venv/\n", encoding="utf-8")
    environment = {
        key: value
        for key, value in os.environ.items()
        if key not in {"PYTEST_ADDOPTS", "PYTEST_CURRENT_TEST", "MAKEFLAGS", "MFLAGS"}
        and not key.startswith("GIT_")
    }
    environment.update(
        SKIP_PRECOMMIT="0",
        UV_NO_SYNC="1",
        UV_PROJECT_ENVIRONMENT=sys.prefix,
        UV_PYTHON=sys.executable,
        VIRTUAL_ENV=sys.prefix,
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONIOENCODING="utf-8",
    )

    launch_mode = getattr(request, "param", None)
    if launch_mode is not None:
        # Real independent uv projects reproduce a foreign caller environment.
        (root / "pyproject.toml").write_text(
            '[project]\nname = "private-launch-fixture"\nversion = "0.0.0"\n'
            f'requires-python = "=={sys.version_info.major}.{sys.version_info.minor}.*"\n'
            "dependencies = []\n",
            encoding="utf-8",
        )
        for name in ("UV_NO_SYNC", "UV_PROJECT_ENVIRONMENT", "UV_PYTHON"):
            environment.pop(name, None)
        foreign = tmp_path / "foreign environment"
        for argv, directory in (
            (["uv", "venv", str(foreign), "--python", sys.executable, "--offline"], root),
            (["uv", "lock", "--offline"], root),
            (["uv", "sync", "--locked", "--offline"], root),
        ):
            outcome = subprocess.run(
                argv,
                cwd=directory,
                env=environment,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=60,
            )
            assert outcome.returncode == 0, outcome.stdout + outcome.stderr
        bin_dir = "Scripts" if os.name == "nt" else "bin"
        python_name = "python.exe" if os.name == "nt" else "python"
        environment["VIRTUAL_ENV"] = str(foreign)
        environment["PATH"] += os.pathsep + str(foreign / bin_dir)
        if launch_mode == "explicit-python":
            environment["UV_PYTHON"] = str(root / ".venv" / bin_dir / python_name)
        elif launch_mode == "explicit-environment":
            environment["UV_PROJECT_ENVIRONMENT"] = str(root / ".venv")

    def fixture_git(*arguments, hooks=False):
        return subprocess.run(
            [
                "git",
                "-c",
                "core.hooksPath=" + (".githooks" if hooks else ".git/fixture-hooks"),
                *arguments,
            ],
            cwd=root,
            env=environment,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
            timeout=60,
        )

    fixture_git("init", "-q")
    binaries = root / ".git/tool-bin"
    binaries.mkdir()
    node_control = binaries / ("node.cmd" if os.name == "nt" else "node")
    node_control.write_text(
        "@echo fixture-node\n" if os.name == "nt" else "#!/bin/sh\necho fixture-node\n",
        encoding="utf-8",
    )
    node_control.chmod(0o755)
    environment["PATH"] = str(binaries) + os.pathsep + environment["PATH"]
    fixture_git("config", "user.name", "Tool History Fixture")
    fixture_git("config", "user.email", "fixture@example.invalid")
    fixture_git("config", "commit.gpgsign", "false")
    fixture_git("add", ".")
    fixture_git("commit", "-qm", "accepted fixture")
    fixture_git(
        "update-ref", "refs/remotes/origin/main", fixture_git("rev-parse", "HEAD").stdout.strip()
    )
    candidate = root / "tools/frontend_gate.py"
    candidate.write_text(
        candidate.read_text(encoding="utf-8") + "\n# Pending tool input.\n", encoding="utf-8"
    )
    make = shutil.which("make") or shutil.which("mingw32-make")

    def run(*, commit=False, staged=False):
        if commit:
            return fixture_git("commit", "-m", "qualified candidate", hooks=True)
        argv = (
            ["uv", "run", "--frozen", "python", "tools/precommit.py"]
            if staged
            else [make, "all"]
            if make
            else ["uv", "run", "--frozen", "python", "tools/precommit.py", "--worktree"]
        )
        result = subprocess.run(
            argv,
            cwd=root,
            env=environment,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
        )
        print(result.stdout + result.stderr)
        return result

    def history():
        return json.loads(
            (root / ".git/mosswork-tools-gate/history.json").read_text(encoding="utf-8")
        )

    def executions():
        path = root / ".git/executions"
        return path.read_text().splitlines() if path.exists() else []

    return root, candidate, environment, fixture_git, run, history, executions


def test_actual_worktree_then_original_commit_reuses_tool_success(actual_tool_history):
    root, candidate, _, fixture_git, run, history, executions = actual_tool_history
    first = run()
    assert first.returncode == 0, first.stdout + first.stderr
    actual = history()
    assert actual["passed"] and actual["complete"] and len(actual["checks"]) == 1
    original = Path(actual["attempt"])
    original_bytes = original.read_bytes()
    assert executions() == ["ran"]
    fixture_git("add", "--", str(candidate.relative_to(root)))
    index = fixture_git("ls-files", "--stage").stdout
    committed = run(commit=True)
    assert "reusing" in committed.stdout + committed.stderr
    assert executions() == ["ran"]
    reused = history()
    assert reused["passed"] and reused["checks"] == []
    assert reused["reused"]["attempt"] == str(original)
    assert original.read_bytes() == original_bytes
    assert fixture_git("ls-files", "--stage").stdout == index
    # Git history is an input too; the completed commit changes the checked head.
    assert run().returncode == 0
    assert executions() == ["ran", "ran"] and not history().get("reused")


def test_actual_tool_success_refuses_changed_and_missing_proof(actual_tool_history):
    root, candidate, environment, fixture_git, run, history, executions = actual_tool_history
    assert run().returncode == 0
    assert run().returncode == 0
    assert executions() == ["ran"]
    candidate.write_text(candidate.read_text(encoding="utf-8") + "# New input.\n", encoding="utf-8")
    assert run().returncode == 0
    assert len(executions()) == 2 and not history().get("reused")
    environment["TOOLS_FIXTURE_COLOR"] = "different"
    assert run().returncode == 0
    assert len(executions()) == 3 and not history().get("reused")
    fixture_git("config", "user.name", "Changed Git input")
    assert run().returncode == 0
    assert len(executions()) == 4 and not history().get("reused")
    node_control = root / ".git/tool-bin" / ("node.cmd" if os.name == "nt" else "node")
    node_control.write_text(
        node_control.read_text(encoding="utf-8") + "echo changed-tool\n", encoding="utf-8"
    )
    assert run().returncode == 0
    assert len(executions()) == 5 and not history().get("reused")
    Path(history()["attempt"]).unlink()  # Deliberately damage only this synthetic fixture proof.
    assert run().returncode == 0
    assert len(executions()) == 6 and not history().get("reused")
    environment["TOOLS_FIXTURE_FAIL"] = "1"
    failed = run()
    assert failed.returncode != 0
    red = history()
    assert not red["passed"] and red["complete"] and len(executions()) == 7
    failed_path = Path(red["attempt"])
    failed_bytes = failed_path.read_bytes()
    environment.pop("TOOLS_FIXTURE_FAIL")
    assert run().returncode == 0
    assert len(executions()) == 8 and not history().get("reused")
    assert failed_path.read_bytes() == failed_bytes


def test_actual_empty_tools_git_shell_cannot_publish_success(actual_tool_history):
    root, candidate, _, fixture_git, run, _, executions = actual_tool_history
    hook = root / ".githooks/test-gate"
    hook.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fixture_git("add", ".githooks/test-gate")
    fixture_git("commit", "-qm", "accepted negative shell fixture")
    fixture_git(
        "update-ref", "refs/remotes/origin/main", fixture_git("rev-parse", "HEAD").stdout.strip()
    )
    candidate.write_text(
        candidate.read_text(encoding="utf-8") + "# Still pending.\n", encoding="utf-8"
    )
    result = run()
    assert result.returncode != 0
    assert "did not complete" in result.stdout + result.stderr
    assert executions() == []


def test_alternate_index_runs_original_tools_without_consuming_worktree_proof(actual_tool_history):
    root, candidate, environment, fixture_git, run, history, executions = actual_tool_history
    assert run().returncode == 0
    original = Path(history()["attempt"])
    original_bytes = original.read_bytes()
    fixture_git("add", "--", str(candidate.relative_to(root)))
    index = root / ".git/index"
    index_bytes = index.read_bytes()
    alternate = root / ".git/alternate-index"
    alternate.write_bytes(index_bytes)
    result = subprocess.run(
        ["uv", "run", "--frozen", "python", "tools/precommit.py"],
        cwd=root,
        env={**environment, "GIT_INDEX_FILE": str(alternate)},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "original fresh tool checks remain required" in result.stdout + result.stderr
    assert executions() == ["ran", "ran"]
    assert index.read_bytes() == index_bytes
    assert original.read_bytes() == original_bytes


def test_unstaged_and_mixed_inputs_cannot_reuse_tool_proof(actual_tool_history):
    root, candidate, _, fixture_git, run, history, executions = actual_tool_history
    other = root / "tools/check_public_source.py"
    other.write_text(
        other.read_text(encoding="utf-8") + "\n# Unstaged tool input.\n", encoding="utf-8"
    )
    assert run().returncode == 0
    assert executions() == ["ran"]
    fixture_git("add", "--", str(candidate.relative_to(root)))
    for _ in range(2):
        assert run(staged=True).returncode == 0
        assert history()["reuse_allowed"] is False and not history().get("reused")
    assert len(executions()) == 3
    fixture_git("add", "--", str(other.relative_to(root)))
    assert run(staged=True).returncode == 0
    assert len(executions()) == 4 and not history().get("reused")
    assert run(staged=True).returncode == 0
    assert len(executions()) == 4 and history().get("reused")
    (root / "runtime.py").write_text("VALUE = 1\n", encoding="utf-8")
    for _ in range(2):
        assert run(staged=True).returncode == 0
        assert history()["reuse_allowed"] is False and not history().get("reused")
    assert len(executions()) == 6


@pytest.mark.parametrize("kind", ["untracked-report", "unstaged-tool"])
def test_tool_fallback_names_index_blockers_and_preserves_fresh_checks(actual_tool_history, kind):
    root, candidate, _, fixture_git, run, history, executions = actual_tool_history
    assert run().returncode == 0
    original = Path(history()["attempt"])
    original_bytes = original.read_bytes()
    fixture_git("add", "--", str(candidate.relative_to(root)))
    name = "unintended-report.xml" if kind == "untracked-report" else "tools/check_public_source.py"
    blocker = root / name
    previous = blocker.read_bytes() if blocker.exists() else None
    blocker.write_bytes((previous or b"") + b"\n# synthetic-private-report-content\n")

    refused_reuse = run(staged=True)
    assert refused_reuse.returncode == 0, refused_reuse.stdout + refused_reuse.stderr
    assert executions() == ["ran", "ran"]
    assert history()["reuse_allowed"] is False and not history().get("reused")
    output = refused_reuse.stdout + refused_reuse.stderr
    assert "TOOLS_GATE_INPUTS:" in output
    assert name in output
    assert "synthetic-private-report-content" not in output
    assert "generated reports outside the checkout" in output
    assert original.read_bytes() == original_bytes

    if previous is None:
        blocker.unlink()
    else:
        blocker.write_bytes(previous)
    assert run(staged=True).returncode == 0
    assert executions() == ["ran", "ran", "ran"] and not history().get("reused")
    assert run(staged=True).returncode == 0
    assert executions() == ["ran", "ran", "ran"] and history().get("reused")


def git(root: Path, *argv: str) -> str:
    return subprocess.check_output(["git", *argv], cwd=root, text=True, encoding="utf-8").strip()


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("SKIP_PRECOMMIT", "0")
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q")
    git(root, "config", "user.name", "Gate Test")
    git(root, "config", "user.email", "test@example.com")
    (root / "README.md").write_text("# Guide\n", encoding="utf-8")
    git(root, "add", "README.md")
    git(root, "commit", "-qm", "fixture")
    return root


def stage(root: Path, path: str, text: str = "# Changed\n") -> None:
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    git(root, "add", "--", path)


@pytest.mark.parametrize(
    "path,expected",
    [
        ("README.md", "docs"),
        ("docs/design/new.md", "docs"),
        ("docs/涓氬姟璇存槑.md", "docs"),
        pytest.param(
            "docs/涓氬姟\n璇存槑.md",
            "docs",
            marks=pytest.mark.skipif(
                os.name == "nt", reason="Windows filenames cannot contain newlines"
            ),
        ),
        ("src/octop/infra/agents/experts/library/example/AGENTS.md", "full"),
        ("packages/moss-harness/src/moss_harness/builtin/md_files/en/AGENTS.md", "full"),
        ("src/octop/config.py", "full"),
        ("dashboard/src/App.tsx", "full"),
        ("pyproject.toml", "full"),
        ("uv.lock", "full"),
        ("tools/new_unknown.py", "full"),
        (".github/workflows/mosswork-release.yml", "full"),
    ],
)
def test_index_selection_does_not_mistake_runtime_content_for_docs(repo: Path, path, expected):
    stage(repo, path)
    assert gate.profile(repo, gate.staged_paths(repo)) == expected


def test_runtime_rename_and_deletion_cannot_enter_docs_shortcut(repo: Path) -> None:
    stage(repo, "src/runtime.md")
    git(repo, "commit", "-qm", "runtime fixture")
    (repo / "docs").mkdir()
    git(repo, "mv", "src/runtime.md", "docs/moved.md")
    assert set(gate.staged_paths(repo)) == {"src/runtime.md", "docs/moved.md"}
    assert gate.profile(repo, gate.staged_paths(repo)) == "full"
    git(repo, "commit", "-qm", "move fixture")
    stage(repo, "src/app.py")
    git(repo, "commit", "-qm", "app fixture")
    git(repo, "rm", "src/app.py")
    assert gate.profile(repo, gate.staged_paths(repo)) == "full"


def test_partial_staging_is_refused_without_modifying_index(repo: Path) -> None:
    stage(repo, "README.md", "# Staged\n")
    before = gate.candidate(repo)
    (repo / "README.md").write_text("# Unstaged\n", encoding="utf-8")
    with pytest.raises(ValueError, match="unstaged changes"):
        gate.assert_staged_content(repo, gate.staged_paths(repo))
    assert gate.candidate(repo) == before
    assert git(repo, "show", ":README.md") == "# Staged"


@pytest.fixture
def pool_hint_repo(tmp_path):
    from tests.unit.deployment.test_test_gate import gate_repo

    def execute(root, environment, label, *args):
        # Match the production uv interpreter selection before its Git launch.
        program = (
            "import json,os,sys\nfrom pathlib import Path\n"
            f"sys.path.insert(0,{str(SOURCE)!r})\n"
            "from tests.unit.deployment.test_test_gate import execute\n"
            "result,_,observed=execute(Path.cwd(),dict(os.environ),sys.argv[1],*sys.argv[2:])\n"
            "print(json.dumps(dict(returncode=result.returncode,stdout=result.stdout,"
            "stderr=result.stderr,observed=observed)))\n"
        )
        child = subprocess.run(
            ["uv", "run", "--frozen", "python", "-c", program, label, *args],
            cwd=root,
            env=environment,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        actual = json.loads(child.stdout)
        result = subprocess.CompletedProcess(
            child.args, actual["returncode"], actual["stdout"], actual["stderr"]
        )
        history = root / ".git/mosswork-test-gate/history.json"
        # Git routes hook output to stderr; use the actual completed receipt.
        plan = json.loads(history.read_text(encoding="utf-8")) if result.returncode == 0 else {}
        return result, plan, actual["observed"]

    root, environment = gate_repo.__wrapped__(tmp_path)
    install_dispatcher(root)
    shutil.copyfile(SOURCE / ".githooks/test-gate", root / ".githooks/test-gate")
    (root / ".githooks/test-gate").chmod(0o755)
    environment.update(
        UV_NO_SYNC="1",
        UV_PROJECT_ENVIRONMENT=sys.prefix,
        UV_PYTHON=sys.executable,
        VIRTUAL_ENV=sys.prefix,
        PYTHONDONTWRITEBYTECODE="1",
    )
    environment.pop("PYTEST_JOBS", None)
    (root / "tests/test_live.py").write_text(
        "import pytest\nfrom pathlib import Path\n\n@pytest.mark.live\ndef test_live():\n"
        "    with Path('output/observed').open('a') as f: f.write('live\\n')\n"
        "    raise AssertionError('live remains required')\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=root, env=environment, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "core.hooksPath=" + str(root / "empty-hooks"),
            "commit",
            "-qm",
            "hint fixture",
        ],
        cwd=root,
        env=environment,
        capture_output=True,
        check=True,
    )
    source = root / "src/first.py"
    source.write_text(source.read_text() + "\n# Pending candidate\n", encoding="utf-8")
    result, plan, observed = execute(root, environment, "actual-baseline")
    assert result.returncode == 0 and plan.get("mode") == "full", result.stdout + result.stderr
    assert sorted(observed) == ["first", "second"]
    subprocess.run(["git", "add", "src/first.py"], cwd=root, env=environment, check=True)
    return root, environment, execute


def test_pool_mismatch_refuses_before_duplicate_tests_and_keeps_original_graph(pool_hint_repo):
    root, environment, execute = pool_hint_repo
    storage = root / ".git/mosswork-test-gate"
    original = {path.name: path.read_bytes() for path in storage.iterdir() if path.is_file()}
    marker = (root / "output/observed").read_bytes()
    index = git(root, "ls-files", "--stage")
    result = subprocess.run(
        [sys.executable, "tools/precommit.py"],
        cwd=root,
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "No tests ran" in result.stderr and "PYTEST_JOBS=1" in result.stderr
    assert "make test-current PYTEST_JOBS=2" in result.stderr
    assert (root / "output/observed").read_bytes() == marker
    assert {
        path.name: path.read_bytes() for path in storage.iterdir() if path.is_file()
    } == original
    assert git(root, "ls-files", "--stage") == index
    receipt = json.loads((root / ".git/mosswork-precommit.json").read_text())
    assert receipt["passed"] is False and receipt["checks"] == []
    same, same_plan, observed = execute(root, environment, "recorded-pool-retry")
    assert same.returncode == 0 and same_plan["mode"] == "affected" and observed == []
    live, _, observed = execute(root, environment, "live-still-required", "--include-live")
    assert live.returncode != 0 and observed == ["live"]
    assert "live remains required" in live.stdout + live.stderr
    changed, changed_plan, _ = execute(
        root, environment, "intentional-new-pool", "--workers", "2", "--full"
    )
    assert changed.returncode == 0 and changed_plan["mode"] == "full"
    # Concurrent Windows appenders can overwrite the private trace; require
    # both original test bodies to pass in the actual worker-produced report.
    cases = list(ET.parse(root / "output/intentional-new-pool.xml").iter("testcase"))
    assert sorted(case.get("name") for case in cases) == ["test_first", "test_second"]
    assert all(len(case) == 0 for case in cases)


@pytest.mark.parametrize("kind", ["source", "environment", "incomplete", "proof", "graph"])
def test_unproven_pool_history_retains_original_full_route(pool_hint_repo, kind):
    root, environment, _ = pool_hint_repo
    storage = root / ".git/mosswork-test-gate"
    if kind == "source":
        source = root / "settings.json"
        source.write_text('{"changed": true}\n', encoding="utf-8")
        subprocess.run(["git", "add", "settings.json"], cwd=root, env=environment, check=True)
    elif kind == "environment":
        environment["MOSSWORK_REAL_TEST_INPUT"] = "changed"
    elif kind == "incomplete":
        (storage / "incomplete.json").write_text("{}", encoding="utf-8")
    elif kind == "proof":
        previous = json.loads((storage / "history.json").read_text())
        Path(previous["attempt"]).write_text("{}", encoding="utf-8")
    else:
        previous = json.loads((storage / "history.json").read_text())
        (storage / previous["graph"]).write_bytes(b"broken private negative fixture")
    marker = (root / "output/observed").read_bytes()
    result = subprocess.run(
        [sys.executable, "tools/precommit.py"],
        cwd=root,
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert result.returncode == gate.FULL_CHECKS, result.stdout + result.stderr
    assert "Application gate: make precommit" in result.stdout
    assert (root / "output/observed").read_bytes() == marker


@pytest.mark.parametrize("change", ["python_body", "python_comment", "new_module"])
@pytest.mark.parametrize("entry", ["commit", "worktree"])
def test_pool_hint_preserves_required_python_changes_before_an_unintended_full_run(
    request, change, entry
):
    root, environment, execute = request.getfixturevalue("pool_hint_repo")
    if change == "new_module":
        changed = root / "tests/unit/test_added_pool.py"
        changed.parent.mkdir(parents=True)
        changed.write_text(
            "from pathlib import Path\n\ndef test_added():\n"
            "    with Path('output/observed').open('a') as f: f.write('added\\n')\n"
            "    assert False\n\ndef test_pending():\n"
            "    with Path('output/observed').open('a') as f: f.write('pending\\n')\n",
            encoding="utf-8",
        )
    else:
        changed = root / "src/first.py"
        if change == "python_body":
            changed.write_text("def value():\n    return 99\n", encoding="utf-8")
        else:
            changed.write_text(
                changed.read_text(encoding="utf-8") + "# Another candidate comment\n",
                encoding="utf-8",
            )
    if entry == "commit":
        subprocess.run(
            ["git", "add", str(changed.relative_to(root))], cwd=root, env=environment, check=True
        )
    storage = root / ".git/mosswork-test-gate"
    original = {p.name: p.read_bytes() for p in storage.iterdir() if p.is_file()}
    marker = (root / "output/observed").read_bytes()
    index = git(root, "ls-files", "--stage")
    result = subprocess.run(
        [sys.executable, "tools/precommit.py", *(["--worktree"] if entry == "worktree" else [])],
        cwd=root,
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    (root / "output/eligible-pool-cli.json").write_text(
        json.dumps(
            {"returncode": result.returncode, "stdout": result.stdout, "stderr": result.stderr}
        ),
        encoding="utf-8",
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "eligible Python changes" in result.stderr and "PYTEST_JOBS=1" in result.stderr
    assert "does not accept current source changes" in result.stderr
    assert "make test-current PYTEST_JOBS=2" in result.stderr
    assert (root / "output/observed").read_bytes() == marker
    assert {p.name: p.read_bytes() for p in storage.iterdir() if p.is_file()} == original
    assert git(root, "ls-files", "--stage") == index
    receipt_name = (
        "mosswork-worktree-validation.json" if entry == "worktree" else "mosswork-precommit.json"
    )
    receipt = json.loads((root / ".git" / receipt_name).read_text(encoding="utf-8"))
    assert receipt["passed"] is False and receipt["checks"] == []
    same_pool = {**environment, "PYTEST_JOBS": "1"}
    current, plan, observed = execute(root, same_pool, "same-pool-current-source")
    if change == "python_comment":
        assert current.returncode == 0 and plan["mode"] == "affected" and observed == []
    else:
        assert current.returncode != 0, current.stdout + current.stderr
        assert observed == (["first"] if change == "python_body" else ["added"])
        if change == "python_body":
            changed.write_text("def value():\n    return 1 + 0\n", encoding="utf-8")
        else:
            changed.write_text(
                changed.read_text(encoding="utf-8").replace("assert False", "assert True"),
                encoding="utf-8",
            )
        repaired, repaired_plan, observed = execute(root, same_pool, "same-pool-repaired-source")
        assert repaired.returncode == 0 and repaired_plan["mode"] == "affected"
        assert sorted(observed) == (["first"] if change == "python_body" else ["added", "pending"])


@pytest.mark.parametrize("condition", ["environment", "configuration"])
def test_python_pool_hint_retains_other_required_full_validation(request, condition):
    root, environment, _ = request.getfixturevalue("pool_hint_repo")
    (root / "src/first.py").write_text("def value():\n    return 99\n", encoding="utf-8")
    if condition == "environment":
        environment["MOSSWORK_REAL_TEST_INPUT"] = "new-context"
    else:
        (root / "settings.json").write_text('{"new": true}\n', encoding="utf-8")
    marker = (root / "output/observed").read_bytes()
    result = subprocess.run(
        [sys.executable, "tools/precommit.py", "--worktree"],
        cwd=root,
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert result.returncode == gate.FULL_CHECKS, result.stdout + result.stderr
    assert "Full application validation is required" in result.stdout
    assert (root / "output/observed").read_bytes() == marker


def install_dispatcher(root: Path) -> None:
    for name in ("tools/precommit.py", "tools/check_public_source.py", ".githooks/pre-commit"):
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(SOURCE / name, target)
    (root / ".githooks/pre-commit").chmod(0o755)


def invoke_dispatcher(root: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(root / "tools/precommit.py")],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def test_actual_docs_dispatcher_checks_nested_links_and_preserves_candidate(repo: Path) -> None:
    install_dispatcher(repo)
    stage(repo, "docs/design/review.md", "[Guide](../../README.md#guide)\n")
    before = gate.candidate(repo)
    result = invoke_dispatcher(repo)
    assert result.returncode == 0, result.stderr
    assert gate.candidate(repo) == before
    receipt = json.loads((repo / ".git/mosswork-precommit.json").read_text(encoding="utf-8"))
    assert receipt["passed"] is True and receipt["profile"] == "docs"
    assert len(receipt["checks"]) == 1 and receipt["commands"] == []
    stage(repo, "docs/design/review.md", "[Missing](missing.md)\n")
    refused = invoke_dispatcher(repo)
    assert refused.returncode == 1 and "broken local link" in refused.stderr
    receipt = json.loads((repo / ".git/mosswork-precommit.json").read_text(encoding="utf-8"))
    assert receipt["passed"] is False


def test_partial_docs_and_unknown_source_have_distinct_failure_codes(repo: Path) -> None:
    install_dispatcher(repo)
    stage(repo, "README.md", "# New\n")
    (repo / "README.md").write_text("# Unstaged\n", encoding="utf-8")
    assert invoke_dispatcher(repo).returncode == 1
    git(repo, "add", "README.md")
    stage(repo, "src/config.py", "value = 1\n")
    result = invoke_dispatcher(repo)
    assert result.returncode == gate.FULL_CHECKS
    assert "make precommit, then (cd dashboard && npm run build)" in result.stdout
    assert "missing or changed data may select the full suite" in result.stdout
    assert "recordings from make test/make all are reused automatically" in result.stdout
    receipt = json.loads((repo / ".git/mosswork-precommit.json").read_text(encoding="utf-8"))
    assert receipt["passed"] is None and receipt["delegated_to_full_gate"] is True
    assert receipt["delegated_commands"] == [
        {"cwd": ".", "argv": ["make", "precommit"]},
        {"cwd": "dashboard", "argv": ["npm", "run", "build"]},
    ]
    assert receipt["test_selection"]["mode"] == "pytest-testmon"
    assert receipt["test_selection"]["recorded_by"] == ["make test", "make all"]
    planned = subprocess.run(
        [sys.executable, str(repo / "tools/precommit.py"), "--plan"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    plan = json.loads(planned.stdout)
    assert plan["delegated_commands"] == receipt["delegated_commands"]
    assert plan["test_selection"] == receipt["test_selection"]
    assert not plan.get("passed")


def test_failed_real_validator_stops_later_processes_and_keeps_parent_index(
    repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stage(repo, "README.md", "# Candidate\n")
    before = gate.candidate(repo)
    marker = tmp_path / "must-not-exist"
    monkeypatch.setenv("GIT_INDEX_FILE", str(repo / ".git/index"))
    # The child initializes a different repository and then fails. It must not
    # read or mutate the parent index through the inherited hook environment.
    child = tmp_path / "child.py"
    child.write_text(
        "import os, subprocess, sys\n"
        "assert 'GIT_INDEX_FILE' not in os.environ\n"
        "subprocess.run(['git', 'init', '-q', 'nested'], check=True)\n"
        "raise SystemExit(7)\n",
        encoding="utf-8",
    )
    results: list[dict] = []
    with pytest.raises(ValueError, match="exited 7"):
        gate.run_commands(
            repo,
            [
                [sys.executable, str(child)],
                [sys.executable, "-c", f"from pathlib import Path; Path({str(marker)!r}).touch()"],
            ],
            results,
        )
    assert len(results) == 1 and results[0]["returncode"] == 7
    assert not marker.exists() and gate.candidate(repo) == before


def test_tools_require_complete_known_validation_scope(repo: Path) -> None:
    for path in gate.TOOL_FILES:
        target = repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("# fixture\n", encoding="utf-8")
    git(repo, "add", *gate.TOOL_FILES)
    assert gate.profile(repo, gate.staged_paths(repo)) == "tools"
    git(repo, "commit", "-qm", "tool fixture")
    git(repo, "rm", "tools/check_public_source.py")
    assert gate.profile(repo, gate.staged_paths(repo)) == "full"


@pytest.mark.parametrize("path", ["tools/test_gate.py", "tests/unit/deployment/test_test_gate.py"])
@pytest.mark.parametrize("extra", [None, "runtime", "configuration", "unknown", "removed"])
def test_local_runner_scope_keeps_real_regressions_and_required_platform_checks(
    repo: Path, path: str, extra: str | None
) -> None:
    for name in gate.TOOL_FILES:
        stage(repo, name, "# Known independent tool\n")
    seed_windows_validation_workflow(repo)
    base = git(repo, "rev-parse", "HEAD")
    if extra == "removed":
        git(repo, "rm", path)
    else:
        stage(repo, path, "# Changed validation runner\n")
        if extra:
            stage(
                repo,
                {
                    "runtime": "src/octop/config.py",
                    "configuration": "pyproject.toml",
                    "unknown": "tools/unclassified.py",
                }[extra],
            )
    assert gate.profile(repo, gate.staged_paths(repo)) == ("tools" if extra is None else "full")
    checks = gate.commands("tools", [path])
    pytest_command = next(argv for argv in checks if "pytest" in argv)
    assert pytest_command.count("tests/unit/deployment/test_test_gate.py") == 1
    mypy_command = next(argv for argv in checks if "mypy" in argv)
    assert "--strict" in mypy_command and "tools/test_gate.py" in mypy_command
    ci_commit(repo, "current independent-runner candidate")
    hosted = gate.ci_plan(repo, base, git(repo, "rev-parse", "HEAD"))
    assert hosted["runtime_matrix"] is (extra is not None)
    assert hosted["windows_validation"] is (extra is None)
    assert hosted["validator_regressions"] is True


@pytest.mark.parametrize("path", ["tools/test_gate.py", "tests/unit/deployment/test_test_gate.py"])
def test_real_runner_tool_history_still_refuses_a_failed_current_candidate(request, path):
    root, _, environment, _, run, history, executions = request.getfixturevalue(
        "actual_tool_history"
    )
    target = root / path
    target.write_text(
        target.read_text(encoding="utf-8") + "\n# Current independent runner edit\n",
        encoding="utf-8",
    )
    first = run()
    assert first.returncode == 0, first.stdout + first.stderr
    assert history()["passed"] and executions() == ["ran"]
    assert run().returncode == 0 and executions() == ["ran"]
    environment["TOOLS_FIXTURE_FAIL"] = "1"
    failed = run()
    assert failed.returncode != 0
    assert not history()["passed"] and not history().get("reused")
    assert executions() == ["ran", "ran"]
    del environment["TOOLS_FIXTURE_FAIL"]
    assert run().returncode == 0
    assert history()["passed"] and not history().get("reused")
    assert executions() == ["ran", "ran", "ran"]


def test_only_hook_line_ending_attributes_are_scoped(repo: Path) -> None:
    for path in gate.TOOL_FILES:
        target = repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("# fixture\n", encoding="utf-8")
    stage(repo, ".gitattributes", ".githooks/* text eol=lf\n")
    assert gate.profile(repo, gate.staged_paths(repo)) == "tools"
    stage(repo, ".gitattributes", "* text eol=lf\n")
    assert gate.profile(repo, gate.staged_paths(repo)) == "full"


def test_candidate_change_during_real_validation_is_refused(repo, tmp_path, monkeypatch):
    install_dispatcher(repo)
    stage(repo, "README.md", "# Candidate\n")
    child = tmp_path / "change-index.py"
    child.write_text(
        "from pathlib import Path\nimport subprocess\n"
        "Path('README.md').write_text('# Changed during check\\n')\n"
        "subprocess.run(['git', 'add', 'README.md'], check=True)\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(repo)
    monkeypatch.setattr(sys, "argv", ["precommit.py"])
    monkeypatch.setattr(
        gate, "commands", lambda _selected, _changed=None: [[sys.executable, str(child)]]
    )
    assert gate.main() == 1
    receipt = json.loads((repo / ".git/mosswork-precommit.json").read_text(encoding="utf-8"))
    assert receipt["passed"] is False and "candidate changed" in receipt["error"]


def test_receipt_belongs_to_linked_worktree_not_common_git_directory(repo, tmp_path) -> None:
    linked = tmp_path / "linked"
    git(repo, "worktree", "add", "-q", "-b", "linked", str(linked))
    install_dispatcher(linked)
    stage(linked, "README.md", "# Linked worktree\n")
    result = invoke_dispatcher(linked)
    assert result.returncode == 0, result.stderr
    admin = Path(git(linked, "rev-parse", "--absolute-git-dir"))
    assert (admin / "mosswork-precommit.json").is_file()
    assert not (repo / ".git/mosswork-precommit.json").exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink fixture")
def test_docs_symlink_uses_full_gate(repo: Path) -> None:
    (repo / "docs").mkdir()
    (repo / "docs/alias.md").symlink_to("../README.md")
    git(repo, "add", "docs/alias.md")
    assert gate.profile(repo, gate.staged_paths(repo)) == "full"


def test_real_git_commit_runs_docs_hook_with_no_make_or_npm(repo: Path, monkeypatch) -> None:
    install_dispatcher(repo)
    stage(repo, "README.md", "# Reviewed\n")
    monkeypatch.setenv("UV_PYTHON", sys.executable)
    result = subprocess.run(
        ["git", "-c", "core.hooksPath=.githooks", "commit", "-m", "checked docs"],
        cwd=repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "docs checks passed" in result.stdout + result.stderr
    assert "make precommit" not in result.stdout + result.stderr
    assert git(repo, "show", "HEAD:README.md") == "# Reviewed"


@pytest.mark.parametrize("failed_tool", ["none", "make", "npm"])
def test_full_hook_preserves_required_commands_and_refuses_real_failures(
    repo: Path,
    tmp_path: Path,
    monkeypatch,
    failed_tool: str,
) -> None:
    install_dispatcher(repo)
    (repo / "dashboard").mkdir()
    stage(repo, "src/config.py", "value = 1\n")
    before = git(repo, "rev-parse", "HEAD")
    shims = tmp_path / "validators"
    shims.mkdir()
    log = tmp_path / "commands.jsonl"
    for name in ("make", "npm"):
        shim = shims / name
        shim.write_text(
            "#!/usr/bin/env python\nimport json, os, sys\nfrom pathlib import Path\n"
            "assert 'GIT_INDEX_FILE' not in os.environ\n"
            "tool = Path(sys.argv[0]).name\n"
            "with open(os.environ['GATE_TEST_LOG'], 'a', encoding='utf-8') as log:\n"
            "    log.write(json.dumps({'tool':tool, 'argv':sys.argv[1:]})+'\\n')\n"
            "raise SystemExit(7 if tool == os.environ['GATE_TEST_FAIL'] else 0)\n",
            encoding="utf-8",
            newline="\n",
        )
        shim.chmod(0o755)
    monkeypatch.setenv("PATH", str(shims) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("UV_PYTHON", sys.executable)
    monkeypatch.setenv("GATE_TEST_LOG", str(log))
    monkeypatch.setenv("GATE_TEST_FAIL", failed_tool)
    result = subprocess.run(
        ["git", "-c", "core.hooksPath=.githooks", "commit", "-m", "full gate"],
        cwd=repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    expected = [{"tool": "make", "argv": ["precommit"]}]
    if failed_tool != "make":
        expected.append({"tool": "npm", "argv": ["run", "build"]})
    assert calls == expected, result.stdout + result.stderr
    if failed_tool != "none":
        assert result.returncode != 0
        assert git(repo, "rev-parse", "HEAD") == before
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        assert git(repo, "rev-parse", "HEAD") != before


def ci_commit(repo: Path, message: str) -> None:
    """Prepare private Git data without inheriting the outer commit's hook."""
    empty_hooks = repo / "fixture-hooks"
    empty_hooks.mkdir(exist_ok=True)
    git(repo, "-c", "core.hooksPath=" + str(empty_hooks), "commit", "-qm", message)


def seed_windows_validation_workflow(repo: Path) -> None:
    path = ".github/workflows/mosswork-ci.yml"
    stage(repo, path, (SOURCE / path).read_text(encoding="utf-8"))
    for path in gate.WINDOWS_VALIDATION_RECIPE_ACTIONS:
        stage(repo, path, (SOURCE / path).read_text(encoding="utf-8"))
    ci_commit(repo, "qualified Windows workflow fixture")


def test_real_committed_ci_scope_defaults_to_both_runtime_matrices(repo: Path) -> None:
    original = git(repo, "rev-parse", "HEAD")
    seed_windows_validation_workflow(repo)
    qualified = git(repo, "rev-parse", "HEAD")
    scenarios = [
        ("Makefile", False),
        ("AGENTS.md", False),
        ("CONTRIBUTING.md", False),
        ("CONTRIBUTING_EN.md", False),
        (".githooks/pre-commit", False),
        ("tests/unit/deployment/test_make_format_gate.py", False),
        ("tests/unit/deployment/test_make_testmon.py", False),
        ("src/octop/config.py", True),
        ("packages/moss-harness/src/moss_harness/config.py", True),
        ("pyproject.toml", True),
        ("uv.lock", True),
        ("tools/precommit.py", False),
        ("tools/frontend_gate.py", False),
        ("tests/unit/deployment/test_frontend_gate.py", False),
        (".github/workflows/mosswork-ci.yml", True),
        (".github/workflows/mosswork-identity-ci.yml", True),
        ("tests/conftest.py", True),
        ("tests/unit/deployment/test_precommit.py", False),
        ("tests/unit/deployment/new_test.py", True),
        ("docs/new.md", True),
        ("unknown-input.json", True),
    ]
    for index, (path, run_runtime) in enumerate(scenarios):
        # Each candidate has the same original parent, without another Git init.
        parent = qualified if path in gate.WINDOWS_VALIDATION_INPUTS else original
        git(repo, "switch", "--quiet", "-c", f"scope-case-{index}", parent)
        base = git(repo, "rev-parse", "HEAD")
        stage(repo, path)
        ci_commit(repo, "candidate")
        plan = gate.ci_plan(repo, base, git(repo, "rev-parse", "HEAD"))
        assert plan["runtime_matrix"] is run_runtime, path
        assert plan["paths"] == [path], path


@pytest.mark.parametrize("operation", ["rename", "delete", "mixed"])
def test_ci_scope_cannot_hide_runtime_changes_behind_validation_inputs(
    repo: Path, operation: str
) -> None:
    stage(repo, "src/runtime.py")
    ci_commit(repo, "runtime baseline")
    base = git(repo, "rev-parse", "HEAD")
    if operation == "rename":
        git(repo, "mv", "src/runtime.py", "Makefile")
    elif operation == "delete":
        git(repo, "rm", "src/runtime.py")
    else:
        stage(repo, "src/runtime.py", "changed = True\n")
        stage(repo, "Makefile")
    ci_commit(repo, "candidate")
    plan = gate.ci_plan(repo, base, git(repo, "rev-parse", "HEAD"))
    assert plan["runtime_matrix"] is True
    assert "src/runtime.py" in plan["paths"]


def test_ci_scope_keeps_full_matrices_for_dispatch_empty_diff_and_shallow_history(
    repo: Path, tmp_path: Path
) -> None:
    base = git(repo, "rev-parse", "HEAD")
    assert gate.ci_plan(repo, "", "")["runtime_matrix"] is True
    assert gate.ci_plan(repo, base, base)["runtime_matrix"] is True
    stage(repo, "Makefile")
    ci_commit(repo, "candidate")
    head = git(repo, "rev-parse", "HEAD")
    shallow = tmp_path / "shallow"
    subprocess.run(
        ["git", "clone", "--quiet", "--depth=1", repo.as_uri(), str(shallow)], check=True
    )
    assert gate.ci_plan(shallow, base, head)["runtime_matrix"] is True
    assert "unavailable" in gate.ci_plan(shallow, base, head)["reason"]


@pytest.mark.parametrize("kind", ["complete", "shallow", "unknown-recipe"])
def test_ci_scope_binds_the_checked_merge_and_requires_its_history_and_recipe(
    repo: Path, tmp_path: Path, kind: str
) -> None:
    seed_windows_validation_workflow(repo)
    stage(repo, "tools/check_public_source.py", "# Initial tool\n")
    ci_commit(repo, "common source")
    common = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-qb", "accepted-base")
    stage(repo, "src/octop/config.py", "ACCEPTED = True\n")
    if kind == "unknown-recipe":
        path = ".github/workflows/mosswork-ci.yml"
        source = (repo / path).read_text(encoding="utf-8")
        assert "timeout-minutes: ${{ matrix.timeout_minutes }}" in source
        stage(
            repo,
            path,
            source.replace(
                "timeout-minutes: ${{ matrix.timeout_minutes }}", "timeout-minutes: 11", 1
            ),
        )
    ci_commit(repo, "accepted base advancement")
    base = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-qb", "feature", common)
    stage(repo, "tools/check_public_source.py", "# Changed tool\n")
    ci_commit(repo, "independent tool change")
    head = git(repo, "rev-parse", "HEAD")
    # Neither available endpoint alone proves the checked composition.
    assert gate.ci_plan(repo, base, head)["runtime_matrix"] is True
    git(repo, "checkout", "accepted-base")
    assert gate.ci_plan(repo, base, head)["runtime_matrix"] is True
    git(repo, "checkout", "feature")
    git(
        repo,
        "-c",
        "core.hooksPath=" + str(repo / "fixture-hooks"),
        "merge",
        "--no-edit",
        "accepted-base",
    )
    checked = git(repo, "rev-parse", "HEAD")
    assert git(repo, "rev-parse", base + ":src/octop/config.py") == git(
        repo, "rev-parse", checked + ":src/octop/config.py"
    )
    checkout = tmp_path / "ci"
    depth = "1" if kind == "shallow" else "2"
    subprocess.run(
        [
            "git",
            "clone",
            "--quiet",
            "--depth=" + depth,
            "--branch",
            "feature",
            repo.as_uri(),
            str(checkout),
        ],
        check=True,
    )
    plan = gate.ci_plan(checkout, base, head)
    assert plan["checked_head"] == checked
    assert plan["runtime_matrix"] is (kind != "complete")
    assert plan["windows_validation"] is (kind == "complete")
    if kind == "shallow":
        assert "unavailable" in plan["reason"]
    else:
        assert plan["paths"] == ["tools/check_public_source.py"]
        if kind == "unknown-recipe":
            assert "recipe" in plan["reason"]
    if kind == "complete":
        # A later checked change must not be hidden behind the old branch head.
        stage(repo, "src/octop/after_head.py", "NEW_RUNTIME = True\n")
        ci_commit(repo, "additional checked runtime source")
        changed = gate.ci_plan(repo, base, head)
        assert changed["runtime_matrix"] is True
        assert "src/octop/after_head.py" in changed["paths"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink fixture")
def test_ci_scope_retains_runtime_matrices_for_nonregular_inputs(repo: Path) -> None:
    base = git(repo, "rev-parse", "HEAD")
    (repo / "AGENTS.md").symlink_to("README.md")
    git(repo, "add", "AGENTS.md")
    ci_commit(repo, "symlink candidate")
    assert gate.ci_plan(repo, base, git(repo, "rev-parse", "HEAD"))["runtime_matrix"] is True


def test_ci_scope_cli_uses_commits_without_inheriting_or_mutating_an_index(
    repo: Path, tmp_path: Path
) -> None:
    install_dispatcher(repo)
    base = git(repo, "rev-parse", "HEAD")
    stage(repo, "Makefile")
    ci_commit(repo, "candidate")
    head = git(repo, "rev-parse", "HEAD")
    index_before = (repo / ".git/index").read_bytes()
    output = tmp_path / "github-output"
    environment = {
        **os.environ,
        "GITHUB_OUTPUT": str(output),
        "GIT_DIR": str(tmp_path / "foreign.git"),
        "GIT_INDEX_FILE": str(tmp_path / "foreign-index"),
    }
    argv = [sys.executable, str(repo / "tools/precommit.py"), "--ci-plan", base, head]
    result = subprocess.run(argv, cwd=repo, env=environment, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    plan = json.loads(result.stdout.removeprefix("CI_SCOPE: "))
    assert plan["runtime_matrix"] is False and plan["paths"] == ["Makefile"]
    output_lines = output.read_text(encoding="utf-8").splitlines()
    assert output_lines[:3] == [
        "runtime_matrix=false",
        "windows_validation=false",
        "validator_regressions=true",
    ]
    assert len(output_lines) == 4
    assert json.loads(output_lines[3].removeprefix("check_matrix=")) == {
        "include": [
            {
                "suite": "release",
                "os": "ubuntu-24.04",
                "check_name": "release-checks",
                "timeout_minutes": 360,
            }
        ]
    }
    assert (repo / ".git/index").read_bytes() == index_before
    assert git(repo, "rev-parse", "HEAD") == head

    output.unlink()
    refused = subprocess.run(
        [*argv[:-2], "HEAD;echo invalid", head],
        cwd=repo,
        env=environment,
        capture_output=True,
        text=True,
    )
    assert refused.returncode != 0 and "CI_SCOPE_REFUSED" in refused.stderr
    assert not output.exists()
    assert (repo / ".git/index").read_bytes() == index_before


def test_committed_validation_tools_keep_windows_checks_without_runtime_jobs(repo: Path) -> None:
    seed_windows_validation_workflow(repo)
    parent = git(repo, "rev-parse", "HEAD")
    for index, path in enumerate(sorted(gate.WINDOWS_VALIDATION_INPUTS)):
        git(repo, "switch", "--quiet", "-c", f"tool-case-{index}", parent)
        base = git(repo, "rev-parse", "HEAD")
        stage(repo, path)
        stage(repo, "CONTRIBUTING.md")
        ci_commit(repo, "independent tool candidate")
        plan = gate.ci_plan(repo, base, git(repo, "rev-parse", "HEAD"))
        assert plan["runtime_matrix"] is False, path
        assert plan["windows_validation"] is True, path
        assert set(plan["paths"]) == {path, "CONTRIBUTING.md"}, path


def test_windows_tool_scope_keeps_runtime_jobs_for_unqualified_workflow(repo: Path) -> None:
    seed_windows_validation_workflow(repo)
    parent = git(repo, "rev-parse", "HEAD")
    stage(repo, "tools/check_public_source.py")
    ci_commit(repo, "qualified positive control")
    positive = gate.ci_plan(repo, parent, git(repo, "rev-parse", "HEAD"))
    assert positive["runtime_matrix"] is False
    assert positive["windows_validation"] is True
    path = ".github/workflows/mosswork-ci.yml"
    source = (SOURCE / path).read_text(encoding="utf-8")
    scenarios = [
        "missing",
        "changed",
        "output-commented",
        "planner-changed",
        "linux-command",
        "linux-selection",
        "linux-tool-selection",
        "linux-history",
    ]
    for index, workflow in enumerate(scenarios):
        # Keep the actual companion action present so each workflow defect matters.
        git(repo, "switch", "--quiet", "-c", f"recipe-case-{index}", parent)
        if workflow != "missing":
            old, new = {
                "changed": (
                    "    timeout-minutes: ${{ matrix.timeout_minutes }}\n",
                    "    timeout-minutes: 11\n",
                ),
                "output-commented": (
                    "      windows_validation: ${{ steps.scope.outputs.windows_validation }}",
                    "#       windows_validation: ${{ steps.scope.outputs.windows_validation }}",
                ),
                "planner-changed": ("id: scope", "id: other-selector"),
                "linux-command": (
                    "      - name: Check independent validation tools and the complete current source",
                    "      - name: Removed independent tool check",
                ),
                "linux-tool-selection": (
                    "        if: ${{ matrix.suite == 'release' && (needs.ci-scope.outputs.windows_validation == 'true') }}\n",
                    "        if: false\n",
                ),
                "linux-history": (
                    "    steps:\n      - uses: actions/checkout@v4\n        with:\n          fetch-depth: 2\n      - uses: astral-sh/setup-uv@v6",
                    "    steps:\n      - uses: actions/checkout@v4\n        with:\n          fetch-depth: 1\n      - uses: astral-sh/setup-uv@v6",
                ),
                "linux-selection": (
                    "    needs: ci-scope\n    strategy:\n",
                    "    needs: other-selector\n    strategy:\n",
                ),
            }[workflow]
            assert old in source
            stage(repo, path, source.replace(old, new))
            ci_commit(repo, "different Windows workflow fixture")
        else:
            git(repo, "rm", path)
            ci_commit(repo, "missing Windows workflow fixture")
        base = git(repo, "rev-parse", "HEAD")
        stage(repo, "tools/check_public_source.py")
        ci_commit(repo, "tool-only candidate")
        plan = gate.ci_plan(repo, base, git(repo, "rev-parse", "HEAD"))
        assert plan["paths"] == ["tools/check_public_source.py"], workflow
        assert plan["runtime_matrix"] is True, workflow
        assert plan["windows_validation"] is False, workflow
        assert "recipe" in plan["reason"], workflow


@pytest.mark.parametrize("operation", ["delete", "rename", "runtime", "execution-helper", "worker"])
def test_windows_tool_scope_refuses_missing_or_mixed_runtime_inputs(
    repo: Path, operation: str
) -> None:
    path = "tools/export_public_source.py"
    stage(repo, path)
    ci_commit(repo, "tool baseline")
    base = git(repo, "rev-parse", "HEAD")
    if operation == "delete":
        git(repo, "rm", path)
    elif operation == "rename":
        git(repo, "mv", path, "tools/unknown.py")
    else:
        stage(repo, path, "# Changed tool\n")
        extra = {
            "runtime": "src/octop/config.py",
            "execution-helper": "tools/test_gate.py",
            "worker": "tools/accept_sudograph_worker.py",
        }[operation]
        stage(repo, extra)
    ci_commit(repo, "candidate requiring runtime checks")
    plan = gate.ci_plan(repo, base, git(repo, "rev-parse", "HEAD"))
    assert plan["runtime_matrix"] is True
    assert plan["windows_validation"] is False


def test_ci_tools_refuses_ineligible_input_before_starting_validators(
    repo: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    base = git(repo, "rev-parse", "HEAD")
    stage(repo, "src/octop/config.py")
    ci_commit(repo, "runtime candidate")

    def must_not_run(*_args: object) -> None:
        raise AssertionError("Runtime input must not enter independent tool validation")

    monkeypatch.setattr(gate, "run_commands", must_not_run)
    output = tmp_path / "outputs"
    output.mkdir()
    monkeypatch.setenv("RUNNER_TEMP", str(output))
    with pytest.raises(ValueError, match="normal workflow"):
        gate.ci_tools(repo, base, git(repo, "rev-parse", "HEAD"))
    assert list(output.iterdir()) == []


@pytest.mark.parametrize("outcome", ["success", "validator-failure", "source-drift"])
def test_ci_tools_real_processes_preserve_parent_index_and_stop_after_failure(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    install_dispatcher(repo)
    for path in gate.TOOL_FILES:
        target = repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(SOURCE / path, target)
    for path in (".github/workflows/mosswork-ci.yml", *gate.WINDOWS_VALIDATION_RECIPE_ACTIONS):
        target = repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(SOURCE / path, target)
    git(repo, "add", ".")
    ci_commit(repo, "complete validator baseline")
    base = git(repo, "rev-parse", "HEAD")
    path = "tests/unit/deployment/test_export_public_source.py"
    stage(repo, path, (repo / path).read_text(encoding="utf-8") + "\n# Changed fixture\n")
    ci_commit(repo, "independent candidate")
    head = git(repo, "rev-parse", "HEAD")
    index_before = (repo / ".git/index").read_bytes()
    output = tmp_path / "outputs"
    output.mkdir()
    foreign = tmp_path / "foreign-index"
    foreign.write_bytes(b"unrelated index bytes")
    log = tmp_path / "validator-calls.jsonl"
    probe = tmp_path / "validator.py"
    probe.write_text(
        "import json, os, sys\nfrom pathlib import Path\n"
        "assert all(k not in os.environ for k in ['GIT_DIR','GIT_INDEX_FILE','GIT_WORK_TREE','GIT_COMMON_DIR','GIT_PREFIX'])\n"
        "assert os.environ.get('GIT_CONFIG_COUNT') == '1'\n"
        "with Path(os.environ['VALIDATOR_LOG']).open('a',encoding='utf-8') as f:\n"
        "    f.write(json.dumps(sys.argv[1:])+'\\n')\n"
        "if os.environ['VALIDATOR_OUTCOME']=='source-drift':\n"
        "    Path('README.md').write_text('changed during validation',encoding='utf-8')\n"
        "raise SystemExit(7 if os.environ['VALIDATOR_OUTCOME']=='validator-failure' else 0)\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("RUNNER_TEMP", str(output))
    monkeypatch.setenv("VALIDATOR_LOG", str(log))
    monkeypatch.setenv("VALIDATOR_OUTCOME", outcome)
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "foreign.git"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(foreign))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.abbrev")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "12")
    original = gate.run_commands

    def execute(root: Path, checks: list[list[str]], results: list[dict]) -> None:
        original(root, [[sys.executable, str(probe), *argv[1:]] for argv in checks], results)

    monkeypatch.setattr(gate, "run_commands", execute)
    if outcome == "success":
        gate.ci_tools(repo, base, head)
    else:
        with pytest.raises(ValueError, match="exited 7|checkout changed"):
            gate.ci_tools(repo, base, head)
    calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert len(calls) == (6 if outcome == "success" else 1)
    receipts = list(output.glob("mosswork-ci-tools-*/receipt.json"))
    assert len(receipts) == 1
    receipt = json.loads(receipts[0].read_text(encoding="utf-8"))
    assert receipt["passed"] is (outcome == "success")
    assert receipt["profile"] == (
        "windows-validation-tools"
        if sys.platform == "win32"
        else sys.platform + "-validation-tools"
    )
    assert receipt["platform"] == sys.platform
    assert os.environ["GIT_INDEX_FILE"] == str(foreign)
    assert foreign.read_bytes() == b"unrelated index bytes"
    assert (repo / ".git/index").read_bytes() == index_before


def seed_tool_worktree(root: Path) -> str:
    for path in (*gate.TOOL_FILES, "tools/test_gate.py", "Makefile"):
        destination = root / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(SOURCE / path, destination)
    git(root, "add", ".")
    ci_commit(root, "complete tool baseline")
    base = git(root, "rev-parse", "HEAD")
    git(root, "update-ref", "refs/remotes/origin/main", base)
    return base


def test_worktree_plan_ignores_stat_only_changes_without_refreshing_index(repo: Path) -> None:
    seed_tool_worktree(repo)
    stage(repo, "src/app.py", "value = 1\n")
    ci_commit(repo, "accepted application fixture")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    stage(repo, "tools/ci_identity_reuse.py", "# Actual pending tool source\n")
    runtime = repo / "src/app.py"
    time.sleep(1.1)  # Exercise ordinary same-content writes across filesystem timestamp precision.
    runtime.write_bytes(runtime.read_bytes())
    before = (repo / ".git/index").read_bytes()
    result = subprocess.run(
        [sys.executable, str(repo / "tools/precommit.py"), "--plan", "--worktree"],
        cwd=repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    plan = json.loads(result.stdout)
    assert plan["profile"] == "tools"
    assert plan["paths"] == ["tools/ci_identity_reuse.py"]
    assert (repo / ".git/index").read_bytes() == before


def test_staged_frontend_with_unavailable_snapshot_delegates_full_checks(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    base = seed_tool_worktree(repo)
    path = "dashboard/src/App.tsx"
    stage(repo, path, "export default function App() {}\n")

    def unavailable_snapshot(_root: Path) -> None:
        raise ValueError("Source links require the full original test command")

    monkeypatch.chdir(repo)
    monkeypatch.setattr(sys, "argv", ["precommit.py", "--plan"])
    monkeypatch.setattr(gate, "worktree_paths", lambda _: ([path], base, "Frontend changes"))
    monkeypatch.setattr(gate, "worktree_inputs", unavailable_snapshot)
    assert gate.main() == 0
    assert json.loads(capsys.readouterr().out)["profile"] == "full"


def test_worktree_scope_includes_pending_commits_and_all_current_sources(repo: Path) -> None:
    base = seed_tool_worktree(repo)
    stage(repo, "tools/ci_identity_reuse.py", "# Pending committed tool change\n")
    ci_commit(repo, "unmerged tool commit")
    stage(repo, "README.md", "# Staged documentation\n")
    stage(repo, "src/app.py", "value = 1\n")
    ci_commit(repo, "unmerged application commit")
    (repo / "src/app.py").write_text("value = 2\n", encoding="utf-8")
    (repo / "untracked.py").write_text("value = 3\n", encoding="utf-8")
    changed, original, _ = gate.worktree_paths(repo)
    assert original == base
    assert set(changed) == {"tools/ci_identity_reuse.py", "README.md", "src/app.py", "untracked.py"}


@pytest.mark.skipif(os.name == "nt", reason="Windows symlinks need additional OS privileges")
def test_unstaged_tool_symlink_cannot_reuse_regular_index_mode(repo: Path) -> None:
    seed_tool_worktree(repo)
    path = repo / "tools/ci_identity_reuse.py"
    path.unlink()
    path.symlink_to(repo / "README.md")
    result = subprocess.run(
        [sys.executable, str(repo / "tools/precommit.py"), "--plan", "--worktree"],
        cwd=repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    plan = json.loads(result.stdout)
    assert plan["profile"] == "full"
    assert "links" in plan["reason"]


@pytest.mark.parametrize(
    "case,expected",
    [
        ("tool", "tools"),
        ("make", "tools"),
        ("docs", "docs"),
        ("missing-base", "full"),
        ("clean", "full"),
        ("unstaged-runtime", "full"),
        ("untracked-runtime", "full"),
        ("committed-runtime", "full"),
        ("deleted-tool", "full"),
    ],
)
def test_actual_worktree_cli_plans_complete_sources_without_borrowing_index(
    repo: Path, tmp_path: Path, case: str, expected: str
) -> None:
    seed_tool_worktree(repo)
    if case == "missing-base":
        git(repo, "update-ref", "-d", "refs/remotes/origin/main")
    if case not in {"clean", "docs", "make"}:
        path = "tools/ci_identity_reuse.py"
        stage(repo, path, (repo / path).read_text(encoding="utf-8") + "\n# tool change\n")
    if case == "docs":
        stage(repo, "docs/new.md", "# Documentation\n")
    if case == "make":
        path = "Makefile"
        stage(repo, path, (repo / path).read_text(encoding="utf-8") + "\n# Changed Make entry\n")
    if case == "unstaged-runtime":
        stage(repo, "src/app.py")
        ci_commit(repo, "runtime baseline in branch")
        (repo / "src/app.py").write_text("# Unstaged runtime\n", encoding="utf-8")
    if case == "untracked-runtime":
        (repo / "unknown.py").write_text("# Unknown source\n", encoding="utf-8")
    if case == "committed-runtime":
        stage(repo, "src/app.py")
        ci_commit(repo, "pending application source")
    if case == "deleted-tool":
        git(repo, "rm", "tools/check_public_source.py")
    index = (repo / ".git/index").read_bytes()
    foreign = tmp_path / "foreign-index"
    foreign.write_bytes(b"foreign original bytes")
    result = subprocess.run(
        [sys.executable, str(repo / "tools/precommit.py"), "--plan", "--worktree"],
        cwd=repo,
        env={
            **os.environ,
            "GIT_INDEX_FILE": str(foreign),
            "GIT_DIR": str(tmp_path / "foreign.git"),
        },
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    plan = json.loads(result.stdout)
    assert plan["profile"] == expected
    assert plan["scope"] == "complete-branch-and-worktree"
    if case in {"tool", "make"}:
        test_command = next(argv for argv in plan["commands"] if "pytest" in argv)
        assert ("tests/unit/deployment/test_make_format_gate.py" in test_command) is (
            case == "make"
        )
        assert ("tests/unit/deployment/test_make_testmon.py" in test_command) is (case == "make")
    if expected == "full":
        assert plan["delegated_commands"] == [
            {"cwd": ".", "argv": ["make", "validate-application"]}
        ]
    assert (repo / ".git/index").read_bytes() == index
    assert foreign.read_bytes() == b"foreign original bytes"


@pytest.mark.parametrize("outcome", ["success", "failed-validator", "new-source"])
def test_worktree_validation_preserves_failure_and_detects_untracked_source_drift(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    seed_tool_worktree(repo)
    stage(repo, "tools/ci_identity_reuse.py", "# Tool source\n")
    index = (repo / ".git/index").read_bytes()
    probe = tmp_path / "validator.py"
    probe.write_text(
        "import os,sys\nfrom pathlib import Path\n"
        "assert 'GIT_INDEX_FILE' not in os.environ\n"
        "assert os.environ['GIT_CONFIG_VALUE_0']=='12'\n"
        "if sys.argv[1]=='new-source': Path('unknown.py').write_text('# added during validation')\n"
        "raise SystemExit(7 if sys.argv[1]=='failed-validator' else 0)\n",
        encoding="utf-8",
    )
    original = gate.run_commands

    def execute(root: Path, checks: list[list[str]], results: list[dict]) -> None:
        original(root, [[sys.executable, str(probe), outcome]], results)

    monkeypatch.setattr(gate, "run_commands", execute)
    monkeypatch.chdir(repo)
    monkeypatch.setattr(sys, "argv", [str(repo / "tools/precommit.py"), "--worktree"])
    monkeypatch.setenv("GIT_INDEX_FILE", str(tmp_path / "unused-index"))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.abbrev")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "12")
    assert gate.main() == (0 if outcome == "success" else 1)
    receipt = json.loads((repo / ".git/mosswork-worktree-validation.json").read_text())
    assert receipt["passed"] is (outcome == "success")
    assert receipt["status"] == ("passed" if outcome == "success" else "failed")
    assert (repo / ".git/index").read_bytes() == index


@pytest.mark.parametrize(
    "path,required",
    [
        ("src/octop/domain.py", False),
        ("packages/moss-harness/src/moss_harness/domain.py", False),
        ("tests/unit/sudograph/test_domain.py", False),
        ("tests/integration/test_acp_api.py", False),
        ("src/outside.py", True),
        ("src/octop/conftest.py", True),
        ("tests/unit/deployment/test_test_gate.py", True),
        ("tests/conftest.py", True),
        ("tests/support/testmon_staged_changes.py", True),
        ("Makefile", True),
        ("pyproject.toml", True),
        ("packages/moss-harness/pyproject.toml", True),
        ("uv.lock", True),
        ("tools/precommit.py", True),
        (".github/workflows/mosswork-ci.yml", True),
        ("docs/guide.md", True),
    ],
)
def test_committed_payload_keeps_product_matrices_and_scopes_validator_regressions(
    repo: Path, path: str, required: bool
) -> None:
    base = git(repo, "rev-parse", "HEAD")
    stage(repo, path)
    ci_commit(repo, "candidate")
    plan = gate.ci_plan(repo, base, git(repo, "rev-parse", "HEAD"))
    assert plan["validator_regressions"] is required
    if not required:
        assert plan["runtime_matrix"] is True
        assert plan["windows_validation"] is False
        assert plan["paths"] == [path]


@pytest.mark.parametrize("extra", ["uv.lock", "conftest.py", "tools/test_gate.py", "docs/guide.md"])
def test_mixed_product_changes_keep_the_complete_validator_regressions(
    repo: Path, extra: str
) -> None:
    base = git(repo, "rev-parse", "HEAD")
    stage(repo, "src/octop/domain.py")
    stage(repo, extra)
    ci_commit(repo, "mixed candidate")
    plan = gate.ci_plan(repo, base, git(repo, "rev-parse", "HEAD"))
    assert plan["validator_regressions"] is True
    assert plan["runtime_matrix"] is True


@pytest.mark.parametrize("operation", ["delete", "rename"])
def test_missing_committed_payload_never_omits_validator_regressions(
    repo: Path, operation: str
) -> None:
    stage(repo, "src/octop/domain.py")
    ci_commit(repo, "baseline")
    base = git(repo, "rev-parse", "HEAD")
    if operation == "delete":
        git(repo, "rm", "src/octop/domain.py")
    else:
        git(repo, "mv", "src/octop/domain.py", "src/octop/new.py")
    ci_commit(repo, "candidate")
    assert gate.ci_plan(repo, base, git(repo, "rev-parse", "HEAD"))["validator_regressions"] is True


@pytest.mark.skipif(os.name == "nt", reason="Windows symlinks need additional OS privileges")
def test_nonregular_product_payload_keeps_validator_regressions(repo: Path) -> None:
    base = git(repo, "rev-parse", "HEAD")
    path = repo / "src/octop/domain.py"
    path.parent.mkdir(parents=True)
    path.symlink_to(repo / "README.md")
    git(repo, "add", ".")
    ci_commit(repo, "linked product input")
    assert gate.ci_plan(repo, base, git(repo, "rev-parse", "HEAD"))["validator_regressions"] is True


@pytest.mark.parametrize(
    "runtime,windows", [(False, False), (False, True), (True, False), (True, True)]
)
def test_native_fail_fast_matrix_preserves_required_names_platforms_and_budgets(runtime, windows):
    plan = gate.CiPlan(
        runtime_matrix=runtime,
        windows_validation=windows,
        validator_regressions=True,
        checked_head="",
        paths=[],
        reason="fixture",
    )
    include = json.loads(gate.ci_check_matrix(plan))["include"]
    expected = [("release-checks", "ubuntu-24.04", 360)]
    if runtime:
        expected += [
            (f"ACP runtime observations ({os})", os, 20)
            for os in ("ubuntu-24.04", "windows-2022", "macos-15-intel")
        ]
        expected += [
            (f"Packaged Sudograph connector interoperability ({os})", os, 360)
            for os in ("ubuntu-24.04", "windows-2022")
        ]
    if windows:
        expected += [("Windows validation tools", "windows-2022", 10)]
    assert [(row["check_name"], row["os"], row["timeout_minutes"]) for row in include] == expected
    assert len({row["check_name"] for row in include}) == len(include)
    workflow = (SOURCE / ".github/workflows/mosswork-ci.yml").read_text(encoding="utf-8")
    assert "      check_matrix: ${{ steps.scope.outputs.check_matrix }}" in workflow
    assert (
        "      fail-fast: true\n      matrix: ${{ fromJSON(needs.ci-scope.outputs.check_matrix) }}"
        in workflow
    )
    assert "    name: ${{ matrix.check_name }}" in workflow
    assert "    timeout-minutes: ${{ matrix.timeout_minutes }}" in workflow
    assert "continue-on-error" not in workflow


@pytest.mark.parametrize(
    "actual_tool_history", ["mixed", "explicit-python", "explicit-environment"], indirect=True
)
def test_tools_bootstrap_preserves_foreign_path_and_explicit_uv_choices(actual_tool_history):
    root, candidate, environment, fixture_git, run, history, executions = actual_tool_history
    first = run()
    assert first.returncode == 0, first.stdout + first.stderr
    original = history()
    assert original["passed"] and original["complete"] and executions() == ["ran"]
    proof = Path(original["attempt"])
    proof_bytes = proof.read_bytes()
    fixture_git("add", "--", str(candidate.relative_to(root)))
    committed = run(commit=True)
    output = committed.stdout + committed.stderr
    assert history()["passed"] and proof.read_bytes() == proof_bytes
    if "UV_PYTHON" in environment or "UV_PROJECT_ENVIRONMENT" in environment:
        assert "[pre-commit] Dispatcher: uv run --no-project python" in output
        assert len(executions()) in {1, 2}
    else:
        dispatch = output.split("[pre-commit] Dispatcher: ", 1)[1].splitlines()[0]
        selected = Path(dispatch)
        assert selected.is_file() and selected.parent.parent == root / ".venv"
        assert executions() == ["ran"]
        assert history()["reused"]["attempt"] == str(proof)


@pytest.mark.parametrize("failed_tool", ["none", "make", "npm"])
def test_project_dispatcher_preserves_full_gate_parent_path(
    repo: Path, tmp_path: Path, failed_tool: str
) -> None:
    import shlex

    install_dispatcher(repo)
    (repo / "dashboard").mkdir()
    stage(repo, "src/config.py", "value = 1\n")
    before = git(repo, "rev-parse", "HEAD")
    environment = {
        key: value
        for key, value in os.environ.items()
        if key not in {"UV_PYTHON", "UV_PROJECT_ENVIRONMENT", "UV_NO_SYNC"}
    }
    venv = subprocess.run(
        ["uv", "venv", str(repo / ".venv"), "--python", sys.executable, "--offline"],
        cwd=repo,
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert venv.returncode == 0, venv.stdout + venv.stderr
    shims = tmp_path / "validators"
    shims.mkdir()
    log = tmp_path / "commands.jsonl"
    parent_path = tmp_path / "caller-path.json"
    capture = tmp_path / "capture_parent.py"
    capture.write_text(
        "import json, os\nfrom pathlib import Path\n"
        "Path(os.environ['GATE_TEST_PARENT_PATH']).write_text(json.dumps(os.environ['PATH']), encoding='utf-8')\n",
        encoding="utf-8",
    )
    hook = repo / ".githooks/pre-commit"
    source = hook.read_text(encoding="utf-8")
    marker = 'cd "$ROOT"\n'
    assert source.count(marker) == 1
    capture_command = (
        shlex.quote(Path(sys.executable).as_posix()) + " " + shlex.quote(capture.as_posix())
    )
    hook.write_text(source.replace(marker, marker + capture_command + "\n"), encoding="utf-8")
    git(repo, "add", ".githooks/pre-commit")
    for name in ("make", "npm"):
        shim = shims / name
        shim.write_text(
            "#!/usr/bin/env python\nimport json, os, sys\nfrom pathlib import Path\n"
            "assert 'GIT_INDEX_FILE' not in os.environ\n"
            "tool = Path(sys.argv[0]).name\n"
            "with open(os.environ['GATE_TEST_LOG'], 'a', encoding='utf-8') as log:\n"
            "    log.write(json.dumps({'tool': tool, 'argv': sys.argv[1:], 'path': os.environ['PATH']})+'\\n')\n"
            "raise SystemExit(7 if tool == os.environ['GATE_TEST_FAIL'] else 0)\n",
            encoding="utf-8",
            newline="\n",
        )
        shim.chmod(0o755)
    environment.update(
        PATH=str(shims) + os.pathsep + environment["PATH"],
        GATE_TEST_LOG=str(log),
        GATE_TEST_PARENT_PATH=str(parent_path),
        GATE_TEST_FAIL=failed_tool,
    )
    result = subprocess.run(
        ["git", "-c", "core.hooksPath=.githooks", "commit", "-m", "full parent PATH control"],
        cwd=repo,
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    expected = [{"tool": "make", "argv": ["precommit"]}]
    if failed_tool != "make":
        expected.append({"tool": "npm", "argv": ["run", "build"]})
    assert [{k: v for k, v in call.items() if k != "path"} for call in calls] == expected
    assert all(
        call["path"] == json.loads(parent_path.read_text(encoding="utf-8")) for call in calls
    )
    assert "[pre-commit] Dispatcher: " in result.stdout + result.stderr
    assert (result.returncode == 0) is (failed_tool == "none"), result.stdout + result.stderr
    assert (git(repo, "rev-parse", "HEAD") != before) is (failed_tool == "none")


@pytest.mark.parametrize("outcome", ["success", "failure"])
def test_independent_ci_tools_use_two_real_workers_and_keep_failure_refusal(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    """Actual pytest workers; export shims isolate only this transport control."""
    for name in gate.TOOL_FILES:
        stage(repo, name, "# Private validator export/static shim\n")
    stage(
        repo,
        "pyproject.toml",
        '[project]\nname="private-ci-pool"\nversion="0.0.0"\n'
        '[tool.pytest.ini_options]\naddopts="--maxfail=1 --maxschedchunk=1"\n',
    )
    output = tmp_path / "actual-ci-pool"
    output.mkdir()
    for index in range(2):
        stage(
            repo,
            f"tests/private_pool/test_case_{index}.py",
            "import json,os\nfrom pathlib import Path\n\ndef test_case(request):\n"
            f"    target=Path(os.environ['CI_POOL_OUTPUT'])/'worker-{index}.json'\n"
            "    target.write_text(json.dumps({'worker':getattr(request.config,'workerinput',{}).get('workerid','serial')}),encoding='utf-8')\n"
            f"    assert os.environ['CI_POOL_FAIL'] != '1' or {index} != 0\n",
        )
    seed_windows_validation_workflow(repo)
    base = git(repo, "rev-parse", "HEAD")
    stage(repo, "tools/frontend_gate.py", "# Current independent validator edit\n")
    ci_commit(repo, "actual CI tool-pool candidate")
    for key, value in {
        "UV_NO_SYNC": "1",
        "UV_PROJECT_ENVIRONMENT": sys.prefix,
        "UV_PYTHON": sys.executable,
        "VIRTUAL_ENV": sys.prefix,
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "PYTEST_ADDOPTS": shlex.join(
            [
                "-p",
                "xdist.plugin",
                "-o",
                "cache_dir=" + (output / "pytest-cache").as_posix(),
                "--junitxml=" + (output / "actual-cases.xml").as_posix(),
            ]
        ),
        "RUNNER_TEMP": str(output),
        "CI_POOL_OUTPUT": str(output),
        "CI_POOL_FAIL": "1" if outcome == "failure" else "0",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(
        gate,
        "commands",
        lambda selected, changed=None: [
            ["uv", "run", "--frozen", "pytest", "tests/private_pool", "-q"]
        ],
    )
    index = (repo / ".git/index").read_bytes()
    if outcome == "failure":
        with pytest.raises(ValueError, match="exited"):
            gate.ci_tools(repo, base, git(repo, "rev-parse", "HEAD"))
    else:
        gate.ci_tools(repo, base, git(repo, "rev-parse", "HEAD"))
    receipts = list(output.glob("mosswork-ci-tools-*/receipt.json"))
    assert len(receipts) == 1
    receipt = json.loads(receipts[0].read_text(encoding="utf-8"))
    assert receipt["passed"] is (outcome == "success")
    assert receipt["checks"][0]["argv"][-2:] == ["-n", "2"]
    assert (repo / ".git/index").read_bytes() == index
    if outcome == "success":
        recorded = [json.loads(p.read_text(encoding="utf-8")) for p in output.glob("worker-*.json")]
        assert {r["worker"] for r in recorded} == {"gw0", "gw1"}
        cases = list(ET.parse(output / "actual-cases.xml").iter("testcase"))
        assert len(cases) == 2
        assert not any(
            c.find("failure") is not None
            or c.find("error") is not None
            or c.find("skipped") is not None
            for c in cases
        )
        assert len(receipt["checks"]) == 3
    else:
        assert len(receipt["checks"]) == 1
        assert receipt["checks"][0]["returncode"] != 0


@pytest.mark.parametrize("extra", [None, "runtime", "configuration", "unknown", "removed"])
def test_browser_workflow_local_tools_keep_original_hosted_runtime(
    repo: Path, extra: str | None
) -> None:
    for name in gate.TOOL_FILES:
        stage(repo, name, "# Known independent validator\n")
    seed_windows_validation_workflow(repo)
    workflow = ".github/workflows/mosswork-browser-ci.yml"
    stage(repo, workflow, "# Existing browser matrix\n")
    ci_commit(repo, "browser workflow baseline")
    base = git(repo, "rev-parse", "HEAD")
    if extra == "removed":
        git(repo, "rm", workflow)
    else:
        stage(repo, workflow, "# Current browser matrix\n")
        if extra:
            stage(
                repo,
                {
                    "runtime": "src/octop/config.py",
                    "configuration": "pyproject.toml",
                    "unknown": "tools/unclassified.py",
                }[extra],
            )
    assert gate.profile(repo, gate.staged_paths(repo)) == ("tools" if extra is None else "full")
    checks = gate.commands("tools", [workflow])
    pytest_command = next(argv for argv in checks if "pytest" in argv)
    assert "tests/unit/deployment/test_ci_action_recipe.py" in pytest_command
    assert "tests/unit/deployment/test_precommit.py" in pytest_command
    ci_commit(repo, "current browser scheduling input")
    hosted = gate.ci_plan(repo, base, git(repo, "rev-parse", "HEAD"))
    assert hosted["runtime_matrix"] is True
    assert hosted["windows_validation"] is False
    assert hosted["validator_regressions"] is True


@pytest.mark.parametrize(
    "path",
    [
        ".github/workflows/mosswork-ci.yml",
        ".github/workflows/mosswork-dashboard-ci.yml",
        ".github/workflows/mosswork-browser-ci.yml",
        ".github/workflows/mosswork-identity-ci.yml",
        ".github/actions/canonical-product-checks/action.yml",
    ],
)
def test_removed_local_workflow_retains_full_fallback(repo: Path, path: str) -> None:
    for name in gate.TOOL_FILES:
        stage(repo, name, "# Known independent validator\n")
    stage(repo, path, "# Existing matrix\n")
    ci_commit(repo, "existing workflow")
    git(repo, "rm", path)
    assert gate.profile(repo, gate.staged_paths(repo)) == "full"


@pytest.mark.parametrize(
    "path",
    [
        ".github/workflows/mosswork-identity-ci.yml",
        ".github/actions/canonical-product-checks/action.yml",
    ],
)
def test_existing_product_ci_source_uses_tools_locally_and_full_hosted_checks(
    repo: Path, path: str
) -> None:
    for name in gate.TOOL_FILES:
        stage(repo, name, "# Known validator\n")
    seed_windows_validation_workflow(repo)
    base = git(repo, "rev-parse", "HEAD")
    stage(repo, path, "# Current CI source\n")
    assert gate.profile(repo, gate.staged_paths(repo)) == "tools"
    ci_commit(repo, "current product CI source")
    plan = gate.ci_plan(repo, base, git(repo, "rev-parse", "HEAD"))
    assert plan["runtime_matrix"] is True and plan["validator_regressions"] is True
    assert plan["windows_validation"] is False
