"""Exercise the offline installer's configuration selection without Docker."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Offline installer uses Bash")
OFFLINE = Path(__file__).resolve().parents[3] / "docker/enterprise/offline"


def run(tmp_path, script):
    return subprocess.run(
        ["bash", "-euc", script, "driver", OFFLINE],
        cwd=tmp_path,
        text=True,
        capture_output=True,
        timeout=10,
    )


@pytest.mark.parametrize(
    ("path", "contents", "expected"),
    [
        (".runtime/.env", "LOCAL_CONFIG=1", "local-start"),
        (".runtime/.env", "DYNAMIC_WORKERS=1", "start"),
        (".env", "LOCAL_CONFIG=1", "local-start"),
        ("site.env", "SITE_ID=office", "start"),
        ("config/site.env", "ROLES=pg", "local-start"),
    ],
)
def test_start_dispatches_by_configuration_kind(tmp_path, path, contents, expected):
    for name in ("start.sh", "local_start.sh", "lifecycle.sh"):
        shutil.copy(OFFLINE / name, tmp_path)
    with (tmp_path / "lifecycle.sh").open("a") as stream:
        stream.write('\nlifecycle_main() { echo "$1"; }\n')
    (tmp_path / "deploy.sh").write_text('#!/bin/bash\necho "$1"\n')
    (tmp_path / "deploy.sh").chmod(0o755)
    target = tmp_path / path
    target.parent.mkdir(exist_ok=True)
    target.write_text(contents + "\n")
    if path == ".runtime/.env":
        (tmp_path / ".env").write_text(
            "LOCAL_CONFIG=1\n" if expected == "start" else "SITE_ID=stale\n"
        )
    result = run(tmp_path, "bash start.sh")
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == expected


@pytest.mark.parametrize("name", ["config", "config/site.env"])
def test_init_rejects_foreign_configuration_links(tmp_path, name):
    root = tmp_path / "site"
    link = root / name
    link.parent.mkdir(parents=True)
    link.symlink_to(tmp_path)
    result = run(tmp_path, 'bash "$1/init.sh" --install-dir "$PWD/site"')
    assert result.returncode != 0
    assert not (tmp_path / "site.env").exists()


@pytest.mark.parametrize("name", [".runtime", ".runtime/.env", ".env", "site.env"])
def test_site_env_rejects_escaping_links(tmp_path, name):
    link = tmp_path / "site" / name
    link.parent.mkdir(parents=True)
    link.symlink_to(tmp_path)
    result = run(
        tmp_path,
        'source "$1/lifecycle.sh"\nsource "$1/local_start.sh"\nruntime_env_file "$PWD/site"',
    )
    assert result.returncode != 0


def test_local_start_refreshes_runtime_path_after_prepare(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "config/site.env").write_text("ROLES=pg\n")
    (tmp_path / "deploy.sh").write_text('echo "$*"\n')
    driver = r"""
source "$1/lifecycle.sh"
source "$1/local_start.sh"
site=$PWD prefix=$PWD release=$PWD requested_role='' version=v1 app=mock
envfile=$(runtime_env_file "$site")
stage_release() { :; }
prepare_images() { :; }
running_snapshot() { echo ready; }
docker() {
  [[ $* == *local_config.py ]]
  mkdir .runtime
  printf 'SITE_ID=office\nROLES=pg\nLOCAL_CONFIG=1\n' > .runtime/.env
}
start_from_config
[[ $envfile == "$site/.runtime/.env" ]]
"""
    result = run(tmp_path, driver)
    assert result.returncode == 0, result.stderr
    assert "--role pg" in result.stdout
    assert not (tmp_path / ".env").exists()


@pytest.mark.parametrize(("role", "validate"), [("control", "1"), ("worker", "0")])
def test_converted_host_uses_operator_config_from_install_prefix(tmp_path, role, validate):
    (tmp_path / "install/config").mkdir(parents=True)
    (tmp_path / "install/config/site.env").write_text("SITE_ID=office\n")
    (tmp_path / "site/.runtime").mkdir(parents=True)
    (tmp_path / "site/.runtime/.env").write_text("SITE_ID=office\n")
    driver = r"""
source "$1/lifecycle.sh"
source "$1/local_start.sh"
site=$PWD/site prefix=$PWD/install release=$PWD app=mock
envfile=$(runtime_env_file "$site")
installed_roles() { printf 'control\nworker-a\nworker-b\n'; }
service_ids() { if [[ $2 == worker-a ]]; then echo running; fi; }
setting() { if [[ $1 == CONTROL_URL ]]; then echo https://edge.test:19181; else echo 10.0.0.8; fi; }
selected() { [[ $1 == ROLE ]]; }
docker() { echo "$*"; }
apply_issued_config
"""
    result = run(tmp_path, driver.replace("ROLE", role))
    assert result.returncode == 0, result.stderr
    assert "LIVE_WORKERS=worker-a " in result.stdout
    assert f"VALIDATE_ONLY={validate}" in result.stdout
    assert f"{tmp_path}/install/config:/operator:ro" in result.stdout
    if role == "worker":
        assert "--add-host edge.test:10.0.0.8" in result.stdout
    else:
        assert "--network none" in result.stdout
