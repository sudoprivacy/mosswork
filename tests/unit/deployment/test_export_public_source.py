"""Public exports include current source while excluding private material and automation."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[3] / "tools/export_public_source.py"
_SPEC = importlib.util.spec_from_file_location("export_public_source", _PATH)
assert _SPEC and _SPEC.loader
exporter = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(exporter)

_CHECK_SPEC = importlib.util.spec_from_file_location(
    "check_public_source", _PATH.with_name("check_public_source.py")
)
assert _CHECK_SPEC and _CHECK_SPEC.loader
checker = importlib.util.module_from_spec(_CHECK_SPEC)
_CHECK_SPEC.loader.exec_module(checker)


def _repo(root: Path) -> None:
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "Export Test"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "test@example.com"], check=True)
    (root / "README.md").write_text("test\n")
    subprocess.run(["git", "-C", str(root), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "fixture"], check=True)


def test_export_includes_dirty_and_untracked_source_but_not_private_material(
    tmp_path: Path,
) -> None:
    root = tmp_path / "repo"
    _repo(root)
    (root / "README.md").write_text("current content\n")
    files = {
        "src/new.py": "current source\n",
        "services/communication/server.go": "package main\n",
        "dashboard/vendor/required.tgz": "required dependency\n",
        "dashboard/src/components/ClientConfigUpdatePrompt/index.tsx": "export default function Prompt() {}\n",
        "desktop/src/company_ui.go": "package main\n",
        "desktop/build-dashboard.py": "# Build assets from source\n",
        "desktop/src/assets/company-dashboard.zip": "generated dashboard\n",
        "desktop/src/assets/company-dashboard.json": "generated asset hashes\n",
        "desktop/src/assets/login.bundle.js": "generated login script\n",
        "desktop/src/assets/login.bundle.css": "generated login styles\n",
        ".github/workflows/release.yml": "name: upstream release\n",
        ".env": "private configuration\n",
        "docker/deploy/.env": "MOSSWORK_PROJECT_NAME=mosswork\n",
        "docker/enterprise/.env.example": "MOSSWORK_PROJECT_NAME=moss-server\n",
        "output/receipt.json": "private receipt\n",
        "docs/company-desktop-runtime-delivery.md": "internal deployment\n",
        "docs/upstream-sync-20261017.md": "internal delivery receipt\n",
        "docs/user-guide.html": "unmaintained generated guide\n",
        "docs/mosswork-introduction.html": "upstream personal edition introduction\n",
        "fnos/docker/app/docker/docker-compose.yaml": "image: ghcr.io/tencentcloud/mosswork:1.0.2b5\n",
        "scripts/build-fpk.sh": "# upstream FPK packager\n",
        "scripts/fnos/common.sh": "# upstream FPK helper\n",
        "tests/unit/test_fnos_docker_persist.py": "# upstream FPK tests\n",
        "scripts/release_download_links.py": 'GITHUB_REPO = "TencentCloud/mosswork"\n',
        "tests/unit/test_release_download_links.py": "# upstream binary assets\n",
        "dashboard/public/experts/avatars/office-automation.svg": "excluded portrait\n",
        ".playwright-cli/session.yaml": "private browser state\n",
        "src/octop/infra/agents/experts/library/office-automation/skills/docx/SKILL.md": "restricted\n",
    }
    for name, data in files.items():
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(data)
    target = tmp_path / "public"
    exporter.export(root, target)
    assert (target / "README.md").read_text() == "current content\n"
    for name in (
        "src/new.py",
        "services/communication/server.go",
        "dashboard/vendor/required.tgz",
        "dashboard/src/components/ClientConfigUpdatePrompt/index.tsx",
        "desktop/src/company_ui.go",
        "desktop/build-dashboard.py",
        "docker/deploy/.env",
        "docker/enterprise/.env.example",
    ):
        assert (target / name).is_file()
    for name in files:
        if exporter.excluded(name) or name.startswith(".github/workflows/"):
            assert not (target / name).exists()
    assert not (target / ".git").exists()
    assert (target / ".github/upstream-workflows/release.yml.disabled").exists()
    manifest = json.loads((target / "PUBLIC_SOURCE.json").read_text())
    assert manifest["source_worktree_dirty"] is True
    assert manifest["git_history_included"] is False
    assert str(root) not in json.dumps(manifest)
    with pytest.raises(ValueError, match="must not exist"):
        exporter.export(root, target)


def test_multihost_delivery_excludes_site_records_and_includes_recovery_guide() -> None:
    assert exporter.excluded(".planning/control-worker/progress.md")
    assert exporter.excluded("docs/design/control-worker-acceptance.md")
    assert exporter.excluded("docs/design/web-control-worker-implementation.md")
    assert not exporter.excluded("docker/enterprise/MULTIHOST.md")
    assert not exporter.excluded("docs/design/workspace-recovery-certificates.md")


def test_export_excludes_nested_local_caches_before_credential_scanning(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _repo(root)
    cache_paths = (
        ".cache/local-input.txt",
        "dashboard/.cache/oracle-source.ts",
        "tools/.cache/acceptance.json",
    )
    for name in cache_paths:
        cached = root / name
        cached.parent.mkdir(parents=True, exist_ok=True)
        cached.write_text("-----BEGIN " + "PRIVATE KEY-----\n" + "A" * 64 + "\n")
    target = tmp_path / "public"
    exporter.export(root, target)
    assert (target / "README.md").read_text() == "test\n"
    assert all(not (target / name).exists() for name in cache_paths)
    manifest = json.loads((target / "PUBLIC_SOURCE.json").read_text())
    assert not any(".cache" in Path(row["path"]).parts for row in manifest["files"])


def test_export_rejects_private_key_and_does_not_write_output(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _repo(root)
    (root / "key.txt").write_text("-----BEGIN " + "PRIVATE KEY-----\n" + "A" * 64 + "\n")
    target = tmp_path / "public"
    with pytest.raises(ValueError, match="value redacted"):
        exporter.export(root, target)
    assert not target.exists()


def test_export_preserves_project_ci_and_archives_unknown_workflows(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _repo(root)
    workflows = root / ".github/workflows"
    workflows.mkdir(parents=True)
    for name in (
        "mosswork-ci.yml",
        "mosswork-dashboard-ci.yml",
        "mosswork-identity-ci.yml",
        "mosswork-release.yml",
        "mosswork-desktop-update.yml",
        "mosswork-cos-publish.yml",
        "mosswork-browser-ci.yml",
        "mosswork-stack-input.yml",
        "auto-tag.yml",
    ):
        (workflows / name).write_text(f"name: {name}\n")
    target = tmp_path / "public"
    exporter.export(root, target)
    for name in (
        "mosswork-ci.yml",
        "mosswork-dashboard-ci.yml",
        "mosswork-identity-ci.yml",
        "mosswork-release.yml",
        "mosswork-desktop-update.yml",
        "mosswork-browser-ci.yml",
        "mosswork-cos-publish.yml",
        "mosswork-stack-input.yml",
    ):
        assert (target / ".github/workflows" / name).is_file()
    assert (target / ".github/workflows/mosswork-cos-publish.yml").is_file()
    assert not (target / ".github/workflows/auto-tag.yml").exists()
    assert (target / ".github/upstream-workflows/auto-tag.yml.disabled").is_file()
    assert checker.check(target) == []


def test_export_preserves_utf8_document_links_and_portable_manifest_paths(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _repo(root)
    (root / "docs").mkdir()
    (root / "docs/业务.md").write_text("# 业务目录\n", encoding="utf-8")
    (root / "README.md").write_text("[业务目录](docs/业务.md)\n", encoding="utf-8")
    target = tmp_path / "public"
    exporter.export(root, target)
    assert checker.check(target) == []
    manifest = json.loads((target / "PUBLIC_SOURCE.json").read_text(encoding="utf-8"))
    paths = [record["path"] for record in manifest["files"]]
    assert "docs/业务.md" in paths
    assert ".github/upstream-workflows/README.md" in paths
    assert all("\\" not in path for path in paths)


def test_export_cannot_target_its_own_repository(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _repo(root)
    with pytest.raises(ValueError, match="outside"):
        exporter.export(root, root / "public")


@pytest.mark.parametrize("autocrlf", ["true", "false"])
def test_export_normalizes_checkout_text_without_changing_source_or_binary(
    tmp_path: Path, autocrlf: str
) -> None:
    root = tmp_path / "repo"
    _repo(root)
    subprocess.run(["git", "-C", str(root), "config", "core.autocrlf", autocrlf], check=True)
    (root / ".gitattributes").write_bytes(b"*.sh text eol=lf\n*.dat -text\n")
    (root / "start.sh").write_bytes(b"#!/bin/bash\nset -euo pipefail\nprintf 'old\\n'\n")
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    index_before = subprocess.check_output(["git", "-C", str(root), "write-tree"])
    files = {
        "start.sh": b"#!/bin/bash\r\nset -euo pipefail\r\nprintf 'current\\n'\r\n",
        "new.command": b"#!/bin/sh\r\nprintf 'new\\n'\n",
        "README.md": b"current unstaged text\r\n",
        "text.dat": b"explicit binary\r\n",
        "binary.bin": b"\x00\xff\r\n\x01",
        "empty.txt": b"",
    }
    for name, data in files.items():
        (root / name).write_bytes(data)
    target = tmp_path / "public"
    exporter.export(root, target)
    for name in ("start.sh", "new.command", "README.md"):
        assert (target / name).read_bytes() == files[name].replace(b"\r\n", b"\n")
    for name in ("text.dat", "binary.bin", "empty.txt"):
        assert (target / name).read_bytes() == files[name]
    assert all((root / name).read_bytes() == data for name, data in files.items())
    assert subprocess.check_output(["git", "-C", str(root), "write-tree"]) == index_before
    manifest = json.loads((target / "PUBLIC_SOURCE.json").read_bytes())
    for item in manifest["files"]:
        assert hashlib.sha256((target / item["path"]).read_bytes()).hexdigest() == item["sha256"]
    assert b"\r\n" not in (target / "PUBLIC_SOURCE.json").read_bytes()
    assert b"\r\n" not in (target / ".github/upstream-workflows/README.md").read_bytes()
    assert checker.check(target) == []


def test_clean_import_can_be_reexported_without_nested_manifest_or_duplicate_records(
    tmp_path: Path,
) -> None:
    root = tmp_path / "repo"
    _repo(root)
    imported = tmp_path / "imported"
    exporter.export(root, imported)
    subprocess.run(["git", "init", "-q", str(imported)], check=True)
    subprocess.run(["git", "-C", str(imported), "config", "user.name", "Export Test"], check=True)
    subprocess.run(
        ["git", "-C", str(imported), "config", "user.email", "test@example.com"], check=True
    )
    subprocess.run(["git", "-C", str(imported), "add", "."], check=True)
    subprocess.run(["git", "-C", str(imported), "commit", "-qm", "clean import"], check=True)
    final = tmp_path / "final"
    exporter.export(imported, final)
    manifest = json.loads((final / "PUBLIC_SOURCE.json").read_text())
    paths = [record["path"] for record in manifest["files"]]
    assert manifest["source_worktree_dirty"] is False
    assert "PUBLIC_SOURCE.json" not in paths
    assert len(paths) == len(set(paths))
    assert checker.check(final) == []


def test_export_validation_catches_missing_images_experts_and_modified_files(
    tmp_path: Path,
) -> None:
    root = tmp_path / "repo"
    _repo(root)
    (root / "README.md").write_text("# Guide\n[Start](#guide)\n![Missing](docs/missing.png)\n")
    skill = root / "src/octop/infra/agents/experts/library/example/skills/help/SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("mosswork agent from-expert missing-expert\n")
    target = tmp_path / "public"
    exporter.export(root, target)
    errors = checker.check(target)
    assert any("broken local link/image" in error for error in errors)
    assert any("missing example expert" in error for error in errors)
    assert not any("broken anchor" in error for error in errors)
    (target / "README.md").write_text("[Bad](#absent)\n")
    errors = checker.check(target)
    assert any("hash mismatch: README.md" in error for error in errors)
    assert any("broken anchor" in error for error in errors)


@pytest.mark.parametrize(
    "name,content",
    [
        (
            "fnos/docker/app/docker/docker-compose.yaml",
            "image: ghcr.io/tencentcloud/mosswork:1.0.2b5\n",
        ),
        ("scripts/downloads.py", 'GITHUB_REPO = "TencentCloud/mosswork"\n'),
        ("desktop/src/build/config.yml", 'productIdentifier: "com.tencent.mosswork"\n'),
        ("desktop/src/build/stamp_version.py", r'identity = "com\.tencent\.mosswork"'),
        (
            "docker/Dockerfile",
            'LABEL org.opencontainers.image.source="https://github.com/TencentCloud/orca"\n',
        ),
    ],
)
def test_distribution_check_rejects_upstream_installation_targets(tmp_path, name, content):
    target = tmp_path / name
    target.parent.mkdir(parents=True)
    target.write_text(content)
    errors = checker.check_distribution(tmp_path)
    assert any("upstream distribution reference" in error for error in errors)


def test_distribution_check_preserves_attribution_but_requires_installer_entry_guard(tmp_path):
    (tmp_path / "README.md").write_text("Based on https://github.com/TencentCloud/Octop\n")
    script = tmp_path / "scripts/install.sh"
    script.parent.mkdir()
    upstream = 'MOSSWORK_REPO="https://github.com/TencentCloud/Octop.git"\n'
    script.write_text(
        "#!/usr/bin/env bash\n"
        "printf '%s\\n' 'mosswork: upstream installer is disabled for this distribution.' >&2\n"
        "exit 1\n" + upstream
    )
    assert checker.check_distribution(tmp_path) == []
    script.write_text("#!/usr/bin/env bash\n" + upstream)
    assert any(
        "upstream distribution reference" in error for error in checker.check_distribution(tmp_path)
    )


@pytest.mark.parametrize(
    "name,content",
    [
        (
            "install-mosswork.sh",
            '#!/usr/bin/env bash\nMOSSWORK_REPO="${MOSSWORK_REPO:-https://github.com/TencentCloud/Octop.git}"\n',
        ),
        (
            "install.ps1",
            '$MossworkRepo = if ($env:MOSSWORK_REPO) { $env:MOSSWORK_REPO } else { "https://github.com/TencentCloud/Octop.git" }\n',
        ),
    ],
)
def test_legacy_installers_cannot_lose_their_guard_by_obscuring_the_upstream_url(
    tmp_path, name, content
):
    script = tmp_path / "scripts" / name
    script.parent.mkdir()
    script.write_text(content)
    assert any("entry guard missing" in error for error in checker.check_distribution(tmp_path))


@pytest.mark.skipif(os.name != "posix", reason="POSIX symbolic-link fixture")
def test_export_preserves_internal_links_but_rejects_external_links(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _repo(root)
    (root / "alias.md").symlink_to("README.md")
    target = tmp_path / "public"
    exporter.export(root, target)
    assert (target / "alias.md").is_symlink()
    assert (target / "alias.md").read_text() == "test\n"
    (root / "external").symlink_to(tmp_path / "outside")
    with pytest.raises(ValueError, match="leaves public source"):
        exporter.export(root, tmp_path / "blocked")


@pytest.mark.parametrize("failure", ["manifest-missing", "hash-mismatch"])
def test_checker_cli_retains_errors_and_gives_the_exact_export_and_recovery_route(
    tmp_path: Path, failure: str
) -> None:
    root = tmp_path / "failed public export"
    root.mkdir()
    if failure == "hash-mismatch":
        (root / "README.md").write_text("changed source\n", encoding="utf-8")
        (root / "PUBLIC_SOURCE.json").write_text(
            json.dumps({"files": [{"path": "README.md", "sha256": "0" * 64}]}),
            encoding="utf-8",
        )
    before = {p.name: p.read_bytes() for p in root.iterdir()}
    result = subprocess.run(
        [sys.executable, str(_PATH.with_name("check_public_source.py")), "--root", str(root)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert result.returncode == 1
    assert str(root.resolve()) in result.stdout
    expected = (
        "hash mismatch: README.md" if failure == "hash-mismatch" else "PUBLIC_SOURCE.json missing"
    )
    assert expected in result.stdout
    assert "tools/export_public_source.py --output <new-directory>" in result.stdout
    assert "tools/check_public_source.py --root <new-directory>" in result.stdout
    assert "Keep the failed export unchanged" in result.stdout
    assert {p.name: p.read_bytes() for p in root.iterdir()} == before
