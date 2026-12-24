"""Run lifecycle_main status against a fake Docker host to check failure reporting."""

import os
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Offline installer uses Bash")
LIFECYCLE = Path(__file__).resolve().parents[3] / "docker/enterprise/offline/lifecycle.sh"

HOST = r"""
flock() { return 0; }
realpath() { python3 -c 'import os,sys; print(os.path.realpath(sys.argv[-1]))' "$@"; }
docker() {
  echo "$*" >> docker.log
  case $1 in
    info) [[ ${DOCKER_INFO:-0} == 0 ]];;
    ps)
      if [[ $FAIL == ps ]]; then echo "Failed to list containers" >&2; return 1; fi
      if [[ $* == *"service=control"* ]]; then
        if [[ $FAIL == vanished ]]; then return 0; fi
        if [[ " ${CONTAINER_IDS:-} " == *" $CONTROL_ID "* ]]; then echo "$CONTROL_ID"; fi
      elif [[ $* == *"--no-trunc"* ]]; then printf '%s\n' ${CONTAINER_IDS:-}
      fi;;
    inspect)
      case $3 in
        *config_files*)
          case $4 in
            "$CONTROL_ID") echo "moss-office|control|$PWD/docker-compose.yml|False";;
            "$WEB_ID") echo "moss-office|web|$PWD/docker-compose.yml|False";;
            "$WORKER_ID") echo "moss-office|worker-a|$PWD/docker-compose.yml|False";;
          esac;;
        *service*)
          if [[ $FAIL == role ]]; then echo "Failed to inspect role" >&2; return 1; fi
          case $4 in
            "$CONTROL_ID") echo control;;
            "$WEB_ID") echo web;;
            "$WORKER_ID") echo worker-a;;
          esac;;
        *Running*)
          if [[ $FAIL == running ]]; then echo "No such container" >&2; return 1; fi
          echo true;;
        *) echo running;;
      esac;;
    compose)
      if [[ $* == *"ps -a "*"worker-a"* ]]; then echo "no such service: worker-a" >&2; return 1; fi
      echo "compose ps output";;
    exec) echo "worker-a 10.0.1.29";;
  esac
}
"""

DRIVER = r"""
set -eo pipefail
if ((BASH_VERSINFO[0] >= 5)); then set -u; fi
source "$1/lifecycle.sh"
lifecycle_main status --install-dir "$2"
"""

CONTROL = "a" * 64
WEB = "b" * 64
WORKER = "c" * 64
ALL = f"{CONTROL} {WEB} {WORKER}"


@pytest.fixture(scope="module")
def bundle(tmp_path_factory):
    root = tmp_path_factory.mktemp("bundle")
    (root / "compose").mkdir()
    subprocess.run(
        ["go", "build", "-o", root / "compose/image-check", LIFECYCLE.with_name("image_check.go")],
        check=True,
        timeout=120,
    )
    script = LIFECYCLE.read_text().replace("$EUID == 0 && $(uname -s) == Linux", "1 == 1")
    (root / "lifecycle.sh").write_text(script)
    (root / "status.sh").write_text(LIFECYCLE.with_name("status.sh").read_text())
    return root


def run_status(
    tmp_path: Path,
    bundle: Path,
    *,
    record='["control", "web", "worker-a"]',
    docker_info=0,
    ids="",
    fail="",
):
    site = tmp_path / "site"
    old = site / "releases/v0.0.19"
    old.mkdir(parents=True)
    (old / "VERSION").write_text("v0.0.19")
    (site / "current").symlink_to("releases/v0.0.19")
    (site / "installed.json").write_text(record)
    (site / ".env").write_text(
        'SITE_ID=office\nWORKERS=\'[{"id":"worker-a"},{"id":"worker-b"}]\'\n'
    )
    (site / "docker-compose.yml").write_text("services: {}\n")
    # Simulate using the extracted bundle to query an installed release without a checker.
    return subprocess.run(
        ["bash", "-c", HOST + DRIVER, bundle / "status.sh", bundle, site],
        cwd=site,
        env={
            "PATH": os.environ["PATH"],
            "DOCKER_INFO": str(docker_info),
            "FAIL": fail,
            "CONTAINER_IDS": ids,
            "CONTROL_ID": CONTROL,
            "WEB_ID": WEB,
            "WORKER_ID": WORKER,
        },
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=10,
    )


def test_status_fails_when_docker_is_unavailable(tmp_path, bundle):
    result = run_status(tmp_path, bundle, docker_info=1)
    assert result.returncode != 0
    assert "Docker daemon is unavailable" in result.stderr
    assert "moss-office v0.0.19" not in result.stdout


def test_status_reports_healthy_host_without_touching_images(tmp_path, bundle):
    result = run_status(tmp_path, bundle, ids=ALL)
    assert result.returncode == 0, result.stderr
    assert "moss-office v0.0.19" in result.stdout
    assert "control web worker-a" in result.stdout
    assert "worker-a 10.0.1.29" in result.stdout
    assert "no containers" not in result.stderr
    calls = (tmp_path / "site/docker.log").read_text().splitlines()
    assert not any(c.startswith(("image ", "run ")) for c in calls)


def test_status_reports_lost_container_for_recorded_role(tmp_path, bundle):
    result = run_status(tmp_path, bundle, ids=f"{CONTROL} {WEB}")
    assert result.returncode != 0
    assert "Recorded roles have no containers on this host: worker-a" in result.stderr
    assert "control web" in result.stdout


def test_status_distinguishes_no_containers_from_unreadable_record(tmp_path, bundle):
    lost = run_status(tmp_path, bundle, ids="")
    assert lost.returncode != 0
    assert "no local containers" in lost.stdout
    assert "Recorded roles have no containers on this host: control web worker-a" in lost.stderr
    other = tmp_path / "other"
    other.mkdir()
    garbage = run_status(other, bundle, record="not json", ids="")
    assert garbage.returncode != 0
    assert "Cannot read recorded roles" in garbage.stderr
    assert "no local containers" not in garbage.stdout


@pytest.mark.parametrize(
    "record",
    [
        "not json",
        "[]",
        '{"control": true}',
        "[web]",
        '["web", 42]',
        '["web", "web"]',
        '["we b"]',
        '["web", "Bad_Role"]',
        '["web", "worker-unknown"]',
    ],
)
def test_status_fails_on_unreadable_record_even_with_containers(tmp_path, bundle, record):
    result = run_status(tmp_path, bundle, record=record, ids=WEB)
    assert result.returncode != 0
    assert "Cannot read recorded roles" in result.stderr
    assert "moss-office v0.0.19" not in result.stdout


def test_status_reports_container_for_unrecorded_role(tmp_path, bundle):
    result = run_status(tmp_path, bundle, record='["control", "web"]', ids=ALL)
    assert result.returncode != 0
    assert "Unrecorded roles have containers on this host: worker-a" in result.stderr
    assert "control web worker-a" in result.stdout


def test_status_reports_both_missing_and_unrecorded_roles(tmp_path, bundle):
    result = run_status(tmp_path, bundle, record='["worker-b"]', ids=WORKER)
    assert result.returncode != 0
    assert "Unrecorded roles have containers on this host: worker-a" in result.stderr
    assert "Recorded roles have no containers on this host: worker-b" in result.stderr
    assert "compose ps output" in result.stdout


@pytest.mark.parametrize(
    "fail, message",
    [
        ("ps", "Failed to list containers"),
        ("role", "Failed to inspect role"),
        ("vanished", "Control container disappeared"),
        ("running", "No such container"),
    ],
)
def test_status_propagates_docker_query_failures(tmp_path, bundle, fail, message):
    result = run_status(tmp_path, bundle, ids=ALL, fail=fail)
    assert result.returncode != 0
    assert message in result.stderr
    assert "no local containers" not in result.stdout
    assert "worker-a 10.0.1.29" not in result.stdout
