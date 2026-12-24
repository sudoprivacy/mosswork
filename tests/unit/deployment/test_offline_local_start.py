"""Entry points must work before Docker, role credentials or root access exist."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Offline installer uses Bash")
OFFLINE = Path(__file__).resolve().parents[3] / "docker/enterprise/offline"


@pytest.mark.parametrize(
    "entry",
    [
        "init",
        "start --role worker",
        "deploy join-code",
        "deploy revoke-join-code",
        "deploy remove-worker",
        "stop",
        "status",
        "upgrade",
        "verify",
    ],
)
def test_help_never_needs_docker_or_writes(tmp_path, entry):
    name, *args = entry.split()
    for source in OFFLINE.glob("*.sh"):
        shutil.copy(source, tmp_path)
    blocker = tmp_path / "docker"
    blocker.write_text("#!/bin/sh\ntouch docker-called\nexit 1\n")
    blocker.chmod(0o755)
    before = set(tmp_path.iterdir())
    result = subprocess.run(
        ["bash", f"{name}.sh", *args, "--help"],
        cwd=tmp_path,
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert "用法" in result.stdout
    if entry == "stop":
        assert "--drain-timeout" in result.stdout and "--timeout" not in result.stdout
    assert set(tmp_path.iterdir()) == before


@pytest.mark.parametrize("marker", [True, False])
def test_extracting_over_installed_site_cannot_run_migrations(tmp_path, marker):
    for name in ("start.sh", "local_start.sh", "lifecycle.sh"):
        shutil.copy(OFFLINE / name, tmp_path)
    (tmp_path / "deploy.sh").write_text("#!/bin/bash\ntouch installer-ran\n")
    (tmp_path / "deploy.sh").chmod(0o755)
    (tmp_path / "VERSION").write_text("v0.0.20\n")
    (tmp_path / ".env").write_text("LOCAL_CONFIG=1\n")
    (tmp_path / "installed.json").write_text('["control"]')
    old = tmp_path / "releases/v0.0.19"
    old.mkdir(parents=True)
    (old / "VERSION").write_text("v0.0.19\n")
    if marker:
        (tmp_path / ".active-version").write_text("v0.0.19\n")
        (tmp_path / "releases/v0.0.20").mkdir()
    result = subprocess.run(
        ["bash", "start.sh"], cwd=tmp_path, capture_output=True, text=True, timeout=10
    )
    assert result.returncode != 0 and "upgrade.sh --site" in result.stderr
    assert not (tmp_path / "installer-ran").exists()
    assert (tmp_path / ".env").read_text() == "LOCAL_CONFIG=1\n"


def test_join_code_checks_control_role_before_compose(tmp_path):
    (tmp_path / ".env").write_text("SITE_ID=office\n")
    driver = """
set -euo pipefail
source "$1/local_start.sh"
site=$PWD envfile=$PWD/.env action=join-code
die() { echo "$*" >&2; exit 1; }
installed_roles() { echo worker-a; }
docker() { exit 42; }
manage_enrollment
"""
    result = subprocess.run(
        ["bash", "-c", driver, "driver", OFFLINE], cwd=tmp_path, capture_output=True, text=True
    )
    assert result.returncode == 1
    assert "本机未部署 Control" in result.stderr


def test_partial_install_rejects_new_version(tmp_path):
    (tmp_path / ".install-version").write_text("v0.0.19\n")
    (tmp_path / "pending-render.json").write_text('["pg"]')
    driver = """
set -euo pipefail
prefix=$PWD site=$PWD base=$PWD
source "$1/lifecycle.sh"
source "$1/local_start.sh"
require_installed_version
"""
    for version, success in (("v0.0.19", True), ("v0.0.20", False)):
        (tmp_path / "VERSION").write_text(version)
        result = subprocess.run(["bash", "-c", driver, "driver", OFFLINE], cwd=tmp_path, timeout=10)
        assert (result.returncode == 0) == success


def test_init_target_does_not_replace_settings(tmp_path):
    command = ["bash", OFFLINE / "init.sh", "--install-dir", tmp_path]
    subprocess.run(command, check=True, timeout=10)
    config = tmp_path / "config/site.env"
    assert config.read_bytes() == (OFFLINE / "config/site.env.template").read_bytes()
    config.write_text("ROLES=pg\n")
    subprocess.run(command, check=True, timeout=10)
    assert config.read_text() == "ROLES=pg\n"


def test_unchanged_start_checks_health_and_config_without_image_operations(tmp_path):
    for name in (
        "config/site.env",
        ".env",
        "installed.json",
        "storage.json",
        "docker-compose.yml",
        "site.fingerprint",
        "secrets/local.json",
        "SHA256SUMS",
    ):
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_text("SITE_ID=office\n")
    driver = r"""
set -euo pipefail
source "$1/local_start.sh"
site=$PWD release=$PWD project=office envfile=$PWD/.env requested_role=''
stage_release() { return 0; }
docker() {
  case $1 in
    ps) echo abc;;
    inspect) echo "abc now running $health";;
    *) exit 20;;
  esac
}
health=healthy
running_snapshot > .installed
start_from_config
health=unhealthy
if running_snapshot >/dev/null; then exit 2; fi
health=healthy
echo ROLES=pg >> config/site.env
[[ $(running_snapshot) != "$(cat .installed)" ]]
touch pending-render.json
if running_snapshot >/dev/null; then exit 3; fi
"""
    result = subprocess.run(
        ["bash", "-c", driver, "driver", OFFLINE],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert "配置未变" in result.stdout
