#!/usr/bin/env python3
"""Export the current source without local history, receipts or restricted materials."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
from pathlib import Path

PROJECT_WORKFLOWS = {
    ".github/workflows/mosswork-browser-ci.yml",
    ".github/workflows/mosswork-ci.yml",
    ".github/workflows/mosswork-dashboard-ci.yml",
    ".github/workflows/mosswork-enterprise-ci.yml",
    ".github/workflows/mosswork-identity-ci.yml",
    ".github/workflows/mosswork-release.yml",
    ".github/workflows/mosswork-desktop-update.yml",
    ".github/workflows/mosswork-cos-publish.yml",
    ".github/workflows/mosswork-stack-input.yml",
}
PUBLIC_ENV_TEMPLATES = {"docker/deploy/.env"}

EXCLUDED = (
    ".git/",
    "PUBLIC_SOURCE.json",
    ".cursor/",
    ".claude/",
    ".codex/",
    ".planning/",
    "docs/design/control-worker-acceptance.md",
    "docs/design/web-control-worker-implementation.md",
    ".playwright-cli/",
    "output/",
    "fnos/",
    "scripts/build-fpk.sh",
    "scripts/fnos/",
    "tests/unit/test_fnos_docker_persist.py",
    "tests/unit/test_fnos_native_stop.py",
    "scripts/release_download_links.py",
    "tests/unit/test_release_download_links.py",
    "src/octop/dashboard/",
    "desktop/src/assets/company-dashboard.zip",
    "desktop/src/assets/company-dashboard.json",
    "desktop/src/assets/login.bundle.js",
    "desktop/src/assets/login.bundle.css",
    "src/octop/infra/agents/experts/library/office-automation/",
    "dashboard/public/experts/avatars/office-automation.svg",
    "docs/assets/model-01-custom.png",
    "docs/assets/model-02-manage.png",
    "docs/assets/mosswork-banner.png",
    "docs/assets/overview.png",
    "docs/assets/qrcode.png",
    "docs/assets/readme-banner-zh.png",
    "docs/assets/readme-banner.png",
    "docs/assets/readme-chat-zh.png",
    "docs/assets/readme-chat.png",
    "docs/assets/setup-01-steps.png",
    "docs/assets/setup-02-admin.png",
    "docs/assets/setup-03-model.png",
    "docs/assets/use-01-login.png",
    "docs/assets/use-02-chat.png",
    "docs/assets/use-03-agent.png",
    "docs/assets/use-04-channels.png",
    "docs/assets/use-05-cron.png",
    "docs/assets/use-06-settings.png",
    "docs/assets/use-07-remote-desktop.png",
    "docs/assets/use-08-browser-ai.png",
    "docs/user-guide.html",
    "docs/mosswork-introduction.html",
    "docs/company-desktop-hybrid.md",
    "docs/company-desktop-upgrade-plan.md",
    "docs/company-desktop-runtime-delivery.md",
    "docs/company-groups-design-20261015.md",
    "docs/company-bots-design-20261015.md",
    "docs/review-fixes-20261013.md",
    "docs/upstream-sync-20261015.md",
    "docs/upstream-sync-20261017.md",
)
SECRET_PATTERNS = (
    re.compile(
        rb"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----(?:\r?\n|\\n)+[A-Za-z0-9+/]{32,}"
    ),
    re.compile(rb"\bgh[pousr]_[A-Za-z0-9]{36,}\b"),
    re.compile(rb"\bgithub_pat_[A-Za-z0-9_]{50,}\b"),
)


def excluded(name: str) -> bool:
    if any(name.startswith(item) if item.endswith("/") else name == item for item in EXCLUDED):
        return True
    parts = Path(name).parts
    if any(part in {"__pycache__", ".venv", ".pytest_cache", ".cache"} for part in parts):
        return True
    if "node_modules" in parts and not name.startswith(
        "src/octop/infra/agents/experts/library/meituan-living-assistant/skills/meituan-deals/scripts/node_modules/"
    ):
        return True
    base = Path(name).name
    return (
        (base == ".env" or base.startswith(".env."))
        and base != ".env.example"
        and name not in PUBLIC_ENV_TEMPLATES
    )


def candidates(root: Path) -> list[str]:
    raw = subprocess.check_output(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"], cwd=root
    )
    return sorted(set(raw.decode().strip("\0").split("\0")) - {""})


def crlf_text_files(root: Path) -> set[str]:
    """Use Git's binary detection and attributes, independent of checkout settings."""
    raw = subprocess.check_output(
        ["git", "ls-files", "--eol", "--cached", "--others", "--exclude-standard", "-z"],
        cwd=root,
    )
    result = set()
    for record in raw.split(b"\0"):
        if not record:
            continue
        info, name = record.split(b"\t", 1)
        fields = info.split()
        if fields[1] in {b"w/crlf", b"w/mixed"} and b"attr/-text" not in fields:
            result.add(name.decode("utf-8"))
    return result


def export(root: Path, destination: Path) -> int:
    root = root.resolve()
    destination = destination.resolve()
    if destination.is_relative_to(root):
        raise ValueError("Choose a destination outside the working repository")
    if destination.exists():
        raise ValueError("Destination must not exist; exports never overwrite a previous snapshot")

    selected: list[tuple[Path, str]] = []
    skipped: list[str] = []
    for name in candidates(root):
        if excluded(name):
            skipped.append(name)
            continue
        source = root / name
        if source.is_symlink():
            resolved = source.resolve()
            if not resolved.is_relative_to(root) or excluded(resolved.relative_to(root).as_posix()):
                raise ValueError(f"Symbolic link leaves public source scope: {name}")
            if source.readlink().is_absolute():
                raise ValueError(f"Absolute symbolic link must be made portable: {name}")
            data = str(source.readlink()).encode()
        elif source.is_file():
            data = source.read_bytes()
        else:
            continue  # Deleted tracked files are intentionally absent from this snapshot.
        if any(pattern.search(data) for pattern in SECRET_PATTERNS):
            raise ValueError(f"Potential credential found; export stopped (value redacted): {name}")
        target_name = name
        if name.startswith(".github/workflows/") and name not in PROJECT_WORKFLOWS:
            target_name = name.replace(".github/workflows/", ".github/upstream-workflows/", 1)
            target_name += ".disabled"
        selected.append((source, target_name))

    normalize = crlf_text_files(root)
    destination.mkdir(parents=True)
    records: list[dict[str, str]] = []
    for source, target_name in selected:
        target = destination / target_name
        target.parent.mkdir(parents=True, exist_ok=True)
        if source.is_symlink():
            shutil.copy2(source, target, follow_symlinks=False)
        else:
            data = source.read_bytes()
            if source.relative_to(root).as_posix() in normalize:
                data = data.replace(b"\r\n", b"\n")
            target.write_bytes(data)
            shutil.copystat(source, target)
        data = str(target.readlink()).encode() if target.is_symlink() else target.read_bytes()
        records.append(
            {
                "path": target_name,
                "type": "symlink" if target.is_symlink() else "file",
                "sha256": hashlib.sha256(data).hexdigest(),
            }
        )

    archive_note = destination / ".github/upstream-workflows/README.md"
    archive_note.parent.mkdir(parents=True, exist_ok=True)
    archive_note.write_text(
        "# Archived upstream workflows\n\n"
        "These files are reference copies with an inactive .disabled extension. "
        "They do not run in GitHub Actions. Before enabling any release automation, "
        "adapt the package name, repository, images, signing identities and credentials. "
        "See ../../docs/open-source-release.md.\n",
        encoding="utf-8",
        newline="\n",
    )
    # Re-exporting an imported source repository regenerates this note and its hash.
    records = [
        record
        for record in records
        if record["path"] != archive_note.relative_to(destination).as_posix()
    ]
    records.append(
        {
            "path": archive_note.relative_to(destination).as_posix(),
            "sha256": hashlib.sha256(archive_note.read_bytes()).hexdigest(),
        }
    )
    # No absolute paths, original working-tree listings, repository credentials or Git history.
    manifest = {
        "project": "mosswork",
        "repository_name": "mosswork-Enterprise",
        "repository_url": "https://github.com/sudoprivacy/mosswork",
        "source_commit": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=root, text=True
        ).strip(),
        "source_worktree_dirty": bool(
            subprocess.check_output(["git", "status", "--porcelain"], cwd=root)
        ),
        "git_history_included": False,
        "text_line_endings": "LF; Git-classified binary and explicit -text files are preserved",
        "upstream_release_workflows_enabled": False,
        "excluded_policy": list(EXCLUDED),
        "excluded_file_count": len(skipped),
        "screening": "Limited credential-pattern screening; not a complete security or license audit",
        "files": records,
    }
    (destination / "PUBLIC_SOURCE.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return len(records)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output", type=Path, required=True, help="A new directory outside this repo"
    )
    args = parser.parse_args()
    count = export(Path(__file__).resolve().parent.parent, args.output)
    print(f"Exported {count} files to {args.output.resolve()}")


if __name__ == "__main__":
    main()
