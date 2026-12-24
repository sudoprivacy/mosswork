"""Exercise the production Bash upgrade driver with stand-ins for Docker and system tools."""

import gzip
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
settings=$(runtime_env_file "$site")
release=$PWD
if [[ ! -f $settings ]]; then echo "DATA_ROOT=$PWD" > "$settings"; fi
bundle=$PWD/delivery
project=moss-office
compose=(docker compose -p "$project")
journal=$site/.upgrade-state
current_version=v0.0.19
if [[ -L current && $(readlink current) == */v0.0.20 ]]; then current_version=v0.0.20; fi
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
cleanup=$CLEANUP
package_tool() { echo v0.0.20; }
df() {
    if [[ $FAIL == small-disk && $3 == */upgrade-backups ]]; then
        echo backup b c 1048577
    else
        echo a b c "${DF_AVAIL:-1048577}"
    fi
}
stop_services() {
    for role in "$@"; do
        if has_role "$role"; then echo "stop $role" >> events; fi
    done
}
stop_workers() { echo "stop workers" >> events; }
activate_release() { ln -sfn "$3" current; [[ $FAIL != activate ]]; }
realpath() {
    if [[ $* == *current ]]; then readlink "$prefix/current";
    elif [[ $* == *".env" ]]; then command realpath "${!#}";
    else echo "$bundle"; fi
}
tail() { :; }
docker() {
    if [[ $1 == info ]]; then echo "$PWD"; return; fi
    if [[ $1 == load ]]; then return 0; fi
    if [[ $1 == run ]]; then
        local args="$*"
        while [[ $# -gt 0 && $1 != /migration/upgrade_host.py ]]; do shift; done
        [[ $# == 7 && $3 == office && $4 == "$digest" && $5 == v0.0.19 &&
           $6 == "$backup_id" && $7 == "${ROLES// /,}" ]] || return 8
        echo "host $2" >> events
        if [[ $2 == finish-rollback || $2 == abort ]]; then
            [[ $FAIL != reject-cleanup ]] || return 41
        fi
        if [[ $2 == joined && -e .upgrade-abort && $(cat .upgrade-abort) == "$digest $backup_id" ]]; then
            return 42
        fi
        if [[ $2 == published && $FAIL == late-marker ]]; then
            echo "$digest $backup_id" > .upgrade-abort
        fi
        if [[ $2 == convert ]]; then
            mkdir -p "$conversion"
            printf 'converted\n' > "$conversion/site.env"
        fi
        if [[ $2 == preflight && $FAIL == unknown ]]; then
            echo "resolve unknown runs before upgrade" >&2
            return 1
        fi
        if [[ $2 == preflight ]]; then
            if [[ $FAIL == large-db ]]; then echo 65536; else echo 0; fi
        fi
        if [[ $2 == dump ]]; then
            [[ $args == *" -v $backup_dir:/backup "* ]] || return 14
            echo "database snapshot" >> events
            [[ $FAIL != backup ]] || return 21
        elif [[ $args == *" -v $backup_dir:/backup "* ]]; then
            return 15
        fi
        if [[ $2 == volumes ]]; then echo inventory; fi
        if [[ $2 == revoked-workers && $FAIL == revoked ]]; then echo b; fi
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
    if [[ ${1:-} == --estimate ]]; then
        if [[ $FAIL == small-disk ]]; then echo 4096; else echo 0; fi
        return
    fi
    echo "local snapshot" >> events
    [[ -f $backup_dir/volumes.tsv ]] || return 11
    if ((${#workers[@]})); then grep -qx inventory "$backup_dir/volumes.tsv" || return 13; fi
    [[ $FAIL != files ]] || return 22
}
"""


def run_upgrade(
    root: Path,
    *,
    roles="control web a b",
    fail="",
    backup="",
    preflight=False,
    df_avail="",
    cleanup="",
):
    delivery = root / "delivery"
    if not delivery.exists():
        delivery.mkdir()
        (delivery / "site_upgrade.sh").symlink_to(OFFLINE / "site_upgrade.sh")
        (delivery / "upgrade_files.sh").write_text(FILES)
        (delivery / "deploy.sh").write_text(INSTALLER)
        (delivery / "SHA256SUMS").write_text("test release")
        (delivery / "images.tsv").write_text("")
        (delivery / "compose").mkdir()
        checker = delivery / "compose/image-check"
        checker.write_text(
            "#!/usr/bin/env bash\n"
            'echo "$*" >> "$PWD/checks.log"\n'
            'echo "sha256:"$(printf "b%.0s" {1..64})\n'
        )
        checker.chmod(0o755)
    return subprocess.run(
        ["bash", "-c", DRIVER, "driver", OFFLINE],
        cwd=root,
        env={
            "PATH": os.environ["PATH"],
            "ROLES": roles,
            "FAIL": fail,
            "PREFLIGHT": str(preflight).lower(),
            "BACKUP": backup,
            "CLEANUP": cleanup,
            "DF_AVAIL": df_avail,
        },
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=12,
    )


@pytest.mark.parametrize("preflight", [True, False])
@pytest.mark.parametrize("failure", ["small-disk", "large-db"])
def test_not_enough_space_stops_before_join_or_drain(tmp_path, failure, preflight):
    (tmp_path / "upgrade-backups").mkdir()
    result = run_upgrade(tmp_path, fail=failure, preflight=preflight, df_avail="1050000")
    assert result.returncode and "备份分区" in result.stderr
    assert "upgrade-backups" in result.stderr
    assert not (tmp_path / ".upgrade-state").exists()
    assert (tmp_path / "events").read_text().splitlines() == ["host validate", "host preflight"]


def test_resume_does_not_reserve_existing_backup_twice(tmp_path):
    batch = tmp_path / "upgrade-backups" / BATCH
    (batch / "files").mkdir(parents=True)
    (batch / "databases").mkdir()
    (tmp_path / ".upgrade-state").write_text(f"stop {DIGEST} control web a b\n")
    for failure in ("small-disk", "large-db"):
        result = run_upgrade(tmp_path, fail=failure, preflight=True)
        assert result.returncode == 0, result.stderr


def test_cleanup_checks_batch_before_removing_progress(tmp_path):
    run_upgrade(tmp_path, preflight=True)
    journal = tmp_path / ".upgrade-state"
    marker = tmp_path / ".upgrade-backup"
    stage = tmp_path / "upgrade-backups" / BATCH
    stage.mkdir(parents=True)
    journal.write_text(f"stop {DIGEST} control web a b\n")
    marker.write_text(f"{DIGEST} {BATCH}\n")
    assert run_upgrade(tmp_path, cleanup="abort", backup="wrong").returncode
    assert journal.exists() and marker.exists()
    (stage / "progress").write_text("joined\n")
    assert run_upgrade(tmp_path, cleanup="abort", backup=BATCH).returncode
    assert journal.exists() and marker.exists()
    (stage / "progress").unlink()
    result = run_upgrade(tmp_path, cleanup="abort", backup=BATCH)
    assert result.returncode == 0, result.stderr
    assert not journal.exists() and not marker.exists()
    assert "host abort" in (tmp_path / "events").read_text()
    assert stage.exists()


def test_finish_rollback_cleans_only_verified_legacy_conversion(tmp_path):
    assert run_upgrade(tmp_path, preflight=True).returncode == 0
    (tmp_path / "delivery/compose/local_config.py").touch()
    old = tmp_path / "releases/v0.0.19"
    old.mkdir(parents=True)
    (tmp_path / "current").symlink_to(old)
    conversion = tmp_path / f".upgrade-config-{DIGEST}"
    conversion.mkdir()
    (conversion / "site.env").write_text("converted")
    dynamic = tmp_path / ".dynamic-workers"
    dynamic.write_text(DIGEST)
    journal = tmp_path / ".upgrade-state"
    journal.write_text(f"restore {DIGEST} control web a b\n")
    batch = tmp_path / ".upgrade-backup"
    batch.write_text(f"{DIGEST} {BATCH}\n")
    cancel = tmp_path / ".upgrade-abort"
    cancel.write_text(f"{DIGEST} {BATCH}\n")
    result = run_upgrade(tmp_path, cleanup="finish-rollback", backup=BATCH, fail="reject-cleanup")
    assert result.returncode == 41, result.stderr
    assert not cancel.exists()
    assert all(item.exists() for item in (dynamic, conversion, journal, batch))
    result = run_upgrade(tmp_path, cleanup="finish-rollback", backup=BATCH)
    assert result.returncode == 0, result.stderr
    assert not any(item.exists() for item in (dynamic, conversion, journal, batch))
    assert (tmp_path / "current").resolve() == old.resolve()
    assert (tmp_path / "events").read_text().count("host finish-rollback") == 2


@pytest.mark.parametrize("other", [False, True])
def test_resume_clears_matching_abort_before_join_and_after_publish(tmp_path, other):
    journal = tmp_path / ".upgrade-state"
    journal.write_text(f"stop {DIGEST} control web a b\n")
    (tmp_path / ".upgrade-backup").write_text(f"{DIGEST} {BATCH}\n")
    marker = tmp_path / ".upgrade-abort"
    contents = f"{DIGEST} {'another' if other else BATCH}\n"
    marker.write_text(contents)
    result = run_upgrade(tmp_path, fail="" if other else "late-marker")
    assert result.returncode == 0, result.stderr
    assert not journal.exists()
    if other:
        assert marker.read_text() == contents
    else:
        assert not marker.exists()


def test_upgrade_keeps_revoked_worker_offline_after_migration(tmp_path):
    result = run_upgrade(tmp_path, fail="revoked")
    assert result.returncode == 0, result.stderr
    events = (tmp_path / "events").read_text()
    assert "migration_b worker" in events
    assert "--node b --defer-init" in events
    assert "--node b migrated=1" not in events
    assert "--node a migrated=1" in events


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


def test_existing_converted_config_is_checked_before_drain(tmp_path):
    delivery = tmp_path / "delivery"
    run_upgrade(tmp_path, preflight=True)
    (delivery / "compose/local_config.py").touch()
    old = tmp_path / "releases/v0.0.19"
    old.mkdir(parents=True)
    (tmp_path / "current").symlink_to(old)
    (tmp_path / "config").mkdir()
    (tmp_path / "config/site.env").write_text("operator-edited\n")
    result = run_upgrade(tmp_path, preflight=True)
    assert result.returncode != 0
    assert "拒绝覆盖" in result.stderr
    assert "stop" not in (tmp_path / "events").read_text()


def test_legacy_site_upgrade_creates_internal_runtime_config(tmp_path):
    delivery = tmp_path / "delivery"
    run_upgrade(tmp_path, preflight=True)
    (delivery / "compose/local_config.py").touch()
    old = tmp_path / "releases/v0.0.19"
    old.mkdir(parents=True)
    (tmp_path / "current").symlink_to(old)
    result = run_upgrade(tmp_path)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "config/site.env").read_text() == "converted\n"
    assert (tmp_path / ".runtime/issued.env").read_text() == "DATA_ROOT=" + str(tmp_path) + "\n"
    assert (tmp_path / ".runtime/.env").read_text() == (
        tmp_path / ".runtime/issued.env"
    ).read_text()
    assert not (tmp_path / ".env").exists()


@pytest.mark.parametrize("original", [".env", "site.env", ".runtime/.env"])
def test_converted_site_moves_runtime_without_readopting_workers(tmp_path, original):
    marker = tmp_path / ".dynamic-workers"
    marker.write_text("previous-bundle")
    operator = tmp_path / "config/site.env"
    operator.parent.mkdir()
    operator.write_text("SANDBOX_SLOTS=4\n")
    issued = f"DATA_ROOT={tmp_path}\n"
    effective = issued
    if original == ".runtime/.env":
        (tmp_path / ".runtime").mkdir()
        (tmp_path / ".runtime/issued.env").write_text(issued)
        effective += "WORKER_OVERRIDES='{}'\n"
    elif original == ".env":
        (tmp_path / "site.env").symlink_to(original)
    (tmp_path / original).write_text(effective)
    assert run_upgrade(tmp_path, preflight=True).returncode == 0
    for helper in ("local_config.py", "legacy_config.py"):
        (tmp_path / "delivery/compose" / helper).touch()
    result = run_upgrade(tmp_path, preflight=True)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / original).read_text() == effective
    assert not (tmp_path / "current").exists()
    result = run_upgrade(tmp_path, fail="activate")
    assert result.returncode != 0
    assert (tmp_path / original).read_text() == effective
    assert (tmp_path / ".runtime/issued.env").read_text() == issued
    assert (tmp_path / ".runtime/.env").read_text() == effective
    # The real activation removes current before clearing the upgrade journal.
    (tmp_path / "current").unlink()
    result = run_upgrade(tmp_path)
    assert result.returncode == 0, result.stderr
    events = (tmp_path / "events").read_text()
    assert "host adopt-workers" not in events and "host convert" not in events
    assert marker.read_text() == "previous-bundle"
    assert operator.read_text() == "SANDBOX_SLOTS=4\n"
    assert (tmp_path / ".runtime/issued.env").read_text() == issued
    assert (tmp_path / ".runtime/.env").read_text() == effective
    for path in (tmp_path / ".env", tmp_path / "site.env"):
        assert not path.exists() and not path.is_symlink()


@pytest.mark.parametrize("preflight", [True, False])
def test_upgrade_preserves_existing_verify_script_before_stopping(tmp_path, preflight):
    entry = tmp_path / "verify.sh"
    entry.write_text("local script")
    result = run_upgrade(tmp_path, preflight=preflight)
    assert result.returncode != 0 and "Refusing to replace" in result.stderr
    assert entry.read_text() == "local script"
    assert not (tmp_path / ".upgrade-state").exists()
    assert not (tmp_path / "events").exists()


def test_resume_after_switch_recovers_journal_without_stopping(tmp_path):
    (tmp_path / "verify.sh").symlink_to("current/verify.sh")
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


def test_each_image_kind_is_slow_verified_at_most_once(tmp_path):
    result = run_upgrade(tmp_path, roles="control a")
    assert result.returncode == 0, (result, (tmp_path / ".upgrade.log").read_text())
    lines = (tmp_path / "checks.log").read_text().splitlines()
    slow = [line.split()[-1] for line in lines if "--fast" not in line]
    assert sorted(slow) == ["app", "edge", "im", "pg"]
    fast_app = [line for line in lines if "--fast" in line and line.split()[-1] == "app"]
    # preflight checks the installed and target app tags; the upgrade entry
    # probes the target once. Migration tasks never verify images.
    assert len(fast_app) == 3


def test_preflight_verify_error_is_not_treated_as_missing_image(tmp_path):
    delivery = tmp_path / "delivery"
    delivery.mkdir()
    (delivery / "site_upgrade.sh").symlink_to(OFFLINE / "site_upgrade.sh")
    (delivery / "upgrade_files.sh").write_text(FILES)
    (delivery / "deploy.sh").write_text(INSTALLER)
    (delivery / "SHA256SUMS").write_text("test release")
    (delivery / "images.tsv").write_text("")
    (delivery / "compose").mkdir()
    checker = delivery / "compose/image-check"
    checker.write_text(
        "#!/usr/bin/env bash\n"
        "if [[ $* == *--fast* && $* == */delivery/images.tsv* ]]; then\n"
        '  echo "inspect failed" >&2; exit 1\n'
        "fi\n"
        'echo "sha256:"$(printf "b%.0s" {1..64})\n'
    )
    checker.chmod(0o755)
    result = run_upgrade(tmp_path, roles="control", preflight=True)
    assert result.returncode != 0
    assert "Cannot verify target app image" in result.stderr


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


def test_preflight_reads_recorded_uncompressed_sizes_instead_of_gzip_l(tmp_path):
    delivery = tmp_path / "delivery"
    delivery.mkdir()
    (delivery / "site_upgrade.sh").symlink_to(OFFLINE / "site_upgrade.sh")
    (delivery / "upgrade_files.sh").write_text(FILES)
    (delivery / "deploy.sh").write_text(INSTALLER)
    (delivery / "SHA256SUMS").write_text("test release")
    (delivery / "images.tsv").write_text("")
    (delivery / "compose").mkdir()
    checker = delivery / "compose/image-check"
    # Target images report "truly missing" on the fast probe; the current
    # release images verify normally.
    checker.write_text(
        "#!/usr/bin/env bash\n"
        "if [[ $* == */delivery/images.tsv* && $* == *--fast* ]]; then exit 0; fi\n"
        'echo "sha256:"$(printf "b%.0s" {1..64})\n'
    )
    checker.chmod(0o755)
    (delivery / "images").mkdir()
    sizes = delivery / "images/sizes.tsv"
    # 5 GiB, which gzip -l reports as ~1 GiB on gzip < 1.12; the preflight
    # must trust sizes.tsv and refuse the upgrade with a small disk.
    sizes.write_text("app 5368709120\nim 5368709120\n")
    result = run_upgrade(tmp_path, roles="control", preflight=True)
    assert result.returncode != 0
    assert "Docker storage needs" in result.stderr
    assert "11534336" in result.stderr
    sizes.write_text("app 256\nim 256\n")
    (delivery / "images/app.tar.gz").write_bytes(gzip.compress(b"tar"))
    result = run_upgrade(tmp_path, roles="control", preflight=True, df_avail="2000000")
    assert result.returncode == 0, result.stderr
    assert "Preflight passed" in result.stdout
