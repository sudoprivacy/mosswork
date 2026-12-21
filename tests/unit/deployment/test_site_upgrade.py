"""Exercise the production Bash upgrade driver with stand-ins for Docker and system tools."""

import hashlib
import os
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Linux offline upgrade driver")
OFFLINE = Path(__file__).resolve().parents[3] / "docker/enterprise/offline"
DIGEST = hashlib.sha256(b"test release").hexdigest()
BATCH = "auto-" + DIGEST

DRIVER = r"""
set -eo pipefail
if ((BASH_VERSINFO[0] >= 5)); then set -u; fi
source "$1/lifecycle.sh"
base=$PWD/delivery
app=installed
prefix=$PWD
site=$PWD
settings=$PWD/.env
release=$PWD
echo "DATA_ROOT=$PWD" > "$settings"
bundle=$PWD/delivery
project=moss-office
compose=(docker compose -p "$project")
journal=$site/.upgrade-state
current_version=v0.0.19
if [[ -L current ]]; then current_version=v0.0.20; fi
roles=($ROLES)
workers=()
services=()
for role in "${roles[@]}"; do
    case $role in
        pg|communication|control|web|edge) services+=("$role");;
        *) workers+=("$role");;
    esac
done
site_upgrade=true
preflight=$PREFLIGHT
backup_id=$BACKUP
package_tool() { echo v0.0.20; }
verified_image() { echo verified; }
df() { echo a b c 1048577; }
stop_services() {
    for role in "$@"; do
        if has_role "$role"; then echo "stop $role" >> events; fi
    done
}
stop_workers() { echo "stop workers" >> events; }
activate_release() { ln -sfn "$3" current; [[ $FAIL != activate ]]; }
realpath() { if [[ $* == *current ]]; then readlink "$prefix/current"; else echo "$bundle"; fi; }
tail() { :; }
docker() {
    if [[ $1 == info ]]; then echo "$PWD"; return; fi
    if [[ $1 == run ]]; then
        local args="$*"
        while [[ $# -gt 0 && $1 != /migration/upgrade_host.py ]]; do shift; done
        [[ $# == 7 && $3 == office && $4 == "$digest" && $5 == v0.0.19 &&
           $6 == "$backup_id" && $7 == "${ROLES// /,}" ]] || return 8
        echo "host $2" >> events
        if [[ $2 == preflight && $FAIL == unknown ]]; then
            echo "resolve unknown runs before upgrade" >&2
            return 1
        fi
        if [[ $2 == dump ]]; then
            [[ $args == *" -v $backup_dir:/backup "* ]] || return 14
            echo "database snapshot" >> events
            [[ $FAIL != backup ]] || return 21
        elif [[ $args == *" -v $backup_dir:/backup "* ]]; then
            return 15
        fi
        if [[ $2 == volumes ]]; then echo inventory; fi
        return 0
    fi
    [[ $* == *" --entrypoint python "* && $* == *" --site office "* &&
       $* == *" --bundle $digest --source v0.0.19 --backup-id $backup_id" ]] || return 9
    while [[ $1 != python ]]; do shift; done
    echo "$2 $5" >> events
    if [[ $FAIL == "$5" ]]; then return 75; fi
    if [[ $5 == worker ]]; then
        touch "$2"
        if [[ $ROLES == *control* ]]; then
            until [[ -f coordinator ]]; do ((SECONDS < 6)) || return 1; sleep 0.01; done
        fi
    elif [[ $5 == control ]]; then
        touch coordinator
        for worker in "${workers[@]}"; do
            until [[ -f migration_$worker ]]; do ((SECONDS < 6)) || return 1; sleep 0.01; done
        done
    elif [[ $5 == health && $FAIL == unhealthy ]]; then
        return 1
    fi
}
upgrade_local
"""

INSTALLER = r"""
set -eu
echo "$* migrated=${MOSS_SITE_MIGRATED:-0} internal=${MOSS_SITE_INTERNAL_EDGE:-0}" >> events
if [[ $FAIL == restore && ${MOSS_SITE_MIGRATED:-0} == 1 ]]; then exit 12; fi
mkdir -p releases/v0.0.20
cp delivery/SHA256SUMS releases/v0.0.20/
"""

FILES = r"""
backup_site_files() {
    echo "local snapshot" >> events
    [[ -f $backup_dir/volumes.tsv ]] || return 11
    if ((${#workers[@]})); then grep -qx inventory "$backup_dir/volumes.tsv" || return 13; fi
    [[ $FAIL != files ]] || return 22
}
"""


def run_upgrade(root: Path, *, roles="control web a b", fail="", backup="", preflight=False):
    delivery = root / "delivery"
    if not delivery.exists():
        delivery.mkdir()
        (delivery / "site_upgrade.sh").symlink_to(OFFLINE / "site_upgrade.sh")
        (delivery / "upgrade_files.sh").write_text(FILES)
        (delivery / "deploy.sh").write_text(INSTALLER)
        (delivery / "SHA256SUMS").write_text("test release")
    return subprocess.run(
        ["bash", "-c", DRIVER, "driver", OFFLINE],
        cwd=root,
        env={
            "PATH": os.environ["PATH"],
            "ROLES": roles,
            "FAIL": fail,
            "PREFLIGHT": str(preflight).lower(),
            "BACKUP": backup,
        },
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=12,
    )


@pytest.mark.parametrize("preflight,fail", [(True, ""), (True, "unknown"), (False, "unknown")])
def test_preflight_and_unknown_runs_do_not_stop(tmp_path, preflight, fail):
    result = run_upgrade(tmp_path, preflight=preflight, fail=fail)
    if fail:
        assert result.returncode and "unknown" in result.stderr
    else:
        assert result.returncode == 0 and "Preflight passed" in result.stdout
    assert (tmp_path / "events").read_text().splitlines() == ["host validate", "host preflight"]
    assert not (tmp_path / "upgrade-backups").exists()
    assert not (tmp_path / ".upgrade-state").exists()


def test_resume_after_switch_recovers_journal_without_stopping(tmp_path):
    assert run_upgrade(tmp_path, roles="control", fail="activate").returncode != 0
    assert (tmp_path / "current").resolve().name == "v0.0.20"
    journal = tmp_path / ".upgrade-state"
    assert journal.read_text().startswith("activate ")
    events = (tmp_path / "events").read_text()
    assert run_upgrade(tmp_path, roles="control", preflight=True).returncode == 0
    assert journal.exists()
    assert run_upgrade(tmp_path, roles="control").returncode == 0
    assert not journal.exists()
    assert run_upgrade(tmp_path, roles="control").returncode == 0
    assert (tmp_path / "events").read_text() == events


@pytest.mark.parametrize(
    "role", ["control web a b", "control", "a", "a b", "pg", "pg web", "communication", "edge"]
)
def test_site_restarts_only_installed_roles(tmp_path, role):
    result = run_upgrade(tmp_path, roles=role)
    assert result.returncode == 0, (result, (tmp_path / ".upgrade.log").read_text())
    events = (tmp_path / "events").read_text()
    roles = role.split()
    assert (tmp_path / ".upgrade-backup").read_text().strip() == f"{DIGEST} {BATCH}"
    assert events.count("local snapshot") == 1
    assert events.count("database snapshot") == int("control" in roles)
    if role == "edge":
        assert "host joined" not in events and "host volumes" not in events
        assert events.index("local snapshot") < events.index("--role edge")
    else:
        progress = tmp_path / "upgrade-backups" / BATCH / "progress"
        assert progress.read_text().strip() == "published"
        assert events.index("host stopped") < events.index("local snapshot")
        assert events.index("local snapshot") < events.index("host backup")
        assert events.index("host backup") < events.index("--role")
    if "control" in roles:
        assert "--migrate-only" in events
        assert (
            events.index("host files")
            < events.index("database snapshot")
            < events.index("host backup")
        )
        assert events.index("initialize begin") < events.index("initialize control")
        assert events.index("initialize ready") < events.index("migrated=1")
        assert events.index("migrated=1") < events.index("initialize health")
    else:
        assert "initialize" not in events
    for node in {"a", "b"}.intersection(roles):
        assert f"--node {node} --defer-init" in events
        assert f"migration_{node} worker" in events
        assert f"--node {node} migrated=1" in events
    if "pg" in roles:
        assert events.index("--role pg") < events.index("host database")
    if "web" in roles:
        assert events.index("stop web") < events.index("stop workers")
        assert events.index("host healthy") < events.index("--role web")
    restored = [
        line.split("--role ")[1].split()[0]
        for line in events.splitlines()
        if "--role " in line and "--migrate-only" not in line and "--defer-init" not in line
    ]
    assert sorted(restored) == sorted("worker" if r in ("a", "b") else r for r in roles)
    assert (tmp_path / "current").resolve().name == "v0.0.20"
    assert not (tmp_path / ".upgrade-state").exists()


@pytest.mark.parametrize(
    "phase,code,completed",
    [
        ("control", 75, "database"),
        ("ready", 75, "database"),
        ("restore", 12, "migrated"),
        ("unhealthy", 1, "online"),
    ],
)
def test_interrupted_upgrade_resumes_without_stopping_again(tmp_path, phase, code, completed):
    result = run_upgrade(tmp_path, roles="control", fail=phase, backup="snapshot")
    assert result.returncode == code, result
    assert not (tmp_path / "current").exists()
    assert (tmp_path / ".upgrade-state").read_text().startswith("restore ")
    progress = tmp_path / "upgrade-backups/snapshot/progress"
    assert progress.read_text().strip() == completed
    if phase in ("ready", "control"):
        assert "migrated=1" not in (tmp_path / "events").read_text()
    assert run_upgrade(tmp_path, roles="control a").returncode != 0
    assert run_upgrade(tmp_path, roles="control", backup="other").returncode != 0
    retry = run_upgrade(tmp_path, roles="control", backup="")
    assert retry.returncode == 0, retry
    events = (tmp_path / "events").read_text()
    assert events.count("stop control") == events.count("database snapshot") == 1
    assert progress.read_text().strip() == "published"
    assert not (tmp_path / ".upgrade-state").exists()
    assert (tmp_path / "current").resolve().name == "v0.0.20"


@pytest.mark.parametrize(
    "failure,code,completed", [("files", 22, "stopped"), ("backup", 21, "files")]
)
def test_backup_failure_blocks_migration_and_resumes(tmp_path, failure, code, completed):
    result = run_upgrade(tmp_path, roles="control", fail=failure)
    assert result.returncode == code
    assert (tmp_path / ".upgrade-state").read_text().startswith("stop ")
    progress = tmp_path / "upgrade-backups" / BATCH / "progress"
    assert progress.read_text().strip() == completed
    assert "--role" not in (tmp_path / "events").read_text()
    assert not (tmp_path / "current").exists()
    assert run_upgrade(tmp_path, roles="control").returncode == 0
    events = (tmp_path / "events").read_text()
    assert events.count("stop control") == 1
    assert events.count("local snapshot") == (2 if failure == "files" else 1)
    assert progress.read_text().strip() == "published"
