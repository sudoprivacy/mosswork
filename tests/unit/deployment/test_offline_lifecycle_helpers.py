"""Exercise the real lifecycle.sh helpers with a stubbed image-check binary."""

import gzip
import os
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Offline installer uses Bash")
OFFLINE = Path(__file__).resolve().parents[3] / "docker/enterprise/offline"
ID = "sha256:" + "c" * 64

DRIVER = r"""
set -eu
source "$1/lifecycle.sh"
base=$PWD/release
site=$PWD/site
mkdir -p "$base/compose" "$site"
cat > "$base/compose/image-check" <<'EOF'
#!/usr/bin/env bash
echo "$*" >> "$CHECK_LOG"
if [[ $* == *--fast* ]]; then
  [[ -n ${FAST_ID:-} ]] || exit 1
  printf '%s\n' "$FAST_ID"
else
  [[ -n ${SLOW_ID:-} ]] || exit 1
  printf '%s\n' "$SLOW_ID"
fi
EOF
chmod +x "$base/compose/image-check"
verified_or_record release app
"""


def run_verified(tmp_path: Path, *, fast_id: str = "", slow_id: str = ""):
    log = tmp_path / "checks.log"
    result = subprocess.run(
        ["bash", "-c", DRIVER, "driver", OFFLINE],
        cwd=tmp_path,
        env={
            "PATH": os.environ["PATH"],
            "FAST_ID": fast_id,
            "SLOW_ID": slow_id,
            "CHECK_LOG": str(log),
        },
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=10,
    )
    return result, log.read_text().splitlines() if log.exists() else []


def test_verified_or_record_returns_id_from_fast_path_without_slow_verify(tmp_path):
    result, calls = run_verified(tmp_path, fast_id=ID, slow_id="")
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == ID
    assert len(calls) == 1 and "--fast" in calls[0] and "app" in calls[0].split()


def test_verified_or_record_falls_back_to_slow_path_once(tmp_path):
    result, calls = run_verified(tmp_path, fast_id="", slow_id=ID)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == ID
    assert len(calls) == 2
    assert "--fast" in calls[0] and "--fast" not in calls[1]


def test_verified_or_record_fails_when_both_paths_fail(tmp_path):
    result, calls = run_verified(tmp_path, fast_id="", slow_id="")
    assert result.returncode != 0
    assert result.stdout.strip() == ""
    assert len(calls) == 2


def test_container_roles_reads_existing_containers_in_canonical_order(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(
        """#!/usr/bin/env bash
case "$1" in
  ps) printf 'id-web\\nid-a\\nid-control\\n' | while read -r id; do echo "$id"; done;;
  inspect)
    case "$4" in
      id-web) echo web;;
      id-a) echo worker-a;;
      id-control) echo control;;
    esac;;
esac
"""
    )
    docker.chmod(0o755)
    driver = (
        "set -e\n"
        "if ((BASH_VERSINFO[0] >= 5)); then set -u; fi\n"
        'source "$1/lifecycle.sh"\n'
        "project=moss-office\n"
        "container_roles\n"
    )
    result = subprocess.run(
        ["bash", "-c", driver, "driver", OFFLINE],
        cwd=tmp_path,
        env={"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["control", "web", "worker-a"]


def test_verify_release_images_repairs_only_required_receipts(tmp_path):
    driver = r"""
set -eu
source "$1/lifecycle.sh"
base=$PWD/release
site=$PWD/site
mkdir -p "$base/compose" "$site"
cat > "$base/compose/image-check" <<'EOF'
#!/usr/bin/env bash
echo "$*" >> "$CHECK_LOG"
if [[ $* == *--fast* ]]; then exit 1; fi
printf '%s\n' "$SLOW_ID"
EOF
chmod +x "$base/compose/image-check"
roles=($ROLES)
verify_release_images release
"""
    for roles, expected in [
        ("control web", ["app", "im"]),
        ("pg edge", ["app", "pg", "edge"]),
        ("worker-a", ["app"]),
    ]:
        log = tmp_path / "checks.log"
        if log.exists():
            log.unlink()
        result = subprocess.run(
            ["bash", "-c", driver, "driver", OFFLINE],
            cwd=tmp_path,
            env={
                "PATH": os.environ["PATH"],
                "ROLES": roles,
                "SLOW_ID": ID,
                "CHECK_LOG": str(log),
            },
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.returncode == 0, result.stderr
        lines = log.read_text().splitlines()
        slow = [line.split()[-1] for line in lines if "--fast" not in line]
        assert slow == expected, roles
        # every kind is fast-probed first, then slow-verified once on a miss
        assert len(lines) == 2 * len(expected)
    log.unlink()
    failed = subprocess.run(
        ["bash", "-c", driver, "driver", OFFLINE],
        cwd=tmp_path,
        env={
            "PATH": os.environ["PATH"],
            "ROLES": "control",
            "SLOW_ID": "",
            "CHECK_LOG": str(log),
        },
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert failed.returncode != 0 and "Cannot verify app image" in failed.stderr


def test_bundle_image_bytes_prefers_recorded_sizes_and_falls_back(tmp_path):
    driver = r"""
set -eu
source "$1/lifecycle.sh"
bundle_image_bytes release app
"""
    images = tmp_path / "release/images"
    images.mkdir(parents=True)
    (images / "sizes.tsv").write_text("app 5368709120\nim 100\n")
    # The recorded size wins even when the archive cannot be decompressed.
    (images / "app.tar.gz").write_bytes(b"not gzip")
    result = subprocess.run(
        ["bash", "-c", driver, "driver", OFFLINE],
        cwd=tmp_path,
        env={"PATH": os.environ["PATH"]},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "5368709120"
    # Bundles without a sizes.tsv record fall back to counting decompressed bytes.
    (images / "sizes.tsv").unlink()
    (images / "app.tar.gz").write_bytes(gzip.compress(b"hello world"))
    result = subprocess.run(
        ["bash", "-c", driver, "driver", OFFLINE],
        cwd=tmp_path,
        env={"PATH": os.environ["PATH"]},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "11"
    # A missing archive and a missing record are reported, not guessed.
    (images / "app.tar.gz").unlink()
    result = subprocess.run(
        ["bash", "-c", driver, "driver", OFFLINE],
        cwd=tmp_path,
        env={"PATH": os.environ["PATH"]},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode != 0 and "Missing" in result.stderr
