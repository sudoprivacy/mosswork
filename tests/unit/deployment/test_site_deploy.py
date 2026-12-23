"""Run the target deploy.sh with a v0.0.19 driver's restore journal and fake Docker."""

import os
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Offline installer uses Bash")
DEPLOY = Path(__file__).resolve().parents[3] / "docker/enterprise/offline/deploy.sh"
DIGEST = "a" * 64
JOURNAL = f"restore {DIGEST} control a\n"
IDENTITY = f"--site office --bundle {DIGEST} --source v0.0.19 --backup-id snapshot"

HOST = r"""
flock() { :; }
realpath() { if [[ -L ${!#} ]]; then readlink "${!#}"; else echo "${!#}"; fi; }
sha256sum() { echo "$DIGEST  $1"; }
df() { echo a b c 1048577; }
stat() { echo 42; }
mv() { command mv -f "$2" "$3"; }
docker() {
    echo "$*" >> events
    case "$*" in
        info*OSType*) echo linux/amd64;;
        info*MemoryLimit*) echo true true;;
        info*DockerRootDir*) echo "$PWD";;
        *"site_migration.py ready "*) return "$READY";;
        *" worker-state "*) if [[ -e started ]]; then echo running; else echo create; fi;;
        *" up "*) touch started;;
        ps*) if [[ -e started ]]; then echo cid; fi;;
        inspect*) echo 'running healthy';;
    esac
}
"""


@pytest.fixture
def deploy(tmp_path):
    old = tmp_path / "releases/v0.0.19"
    new = tmp_path / "releases/v0.0.20"
    old.mkdir(parents=True)
    (old / "VERSION").write_text(old.name)
    (tmp_path / "current").symlink_to(old)
    (tmp_path / ".env").write_text(f"SITE_ID=office\nDATA_ROOT={tmp_path}/data\n")
    (tmp_path / ".upgrade-state").write_text(JOURNAL)
    (new / "compose").mkdir(parents=True)
    (new / "compose/checks.py").touch()
    (new / "VERSION").write_text(new.name)
    (new / "images.tsv").touch()
    (new / "lifecycle.sh").write_text(
        DEPLOY.with_name("lifecycle.sh").read_text().replace("ln -sT", "ln -s")
        + f'\nverified_image() {{ echo "sha256:{DIGEST}"; }}\n'
    )
    # Replace Linux host checks and Bash 4-only syntax for macOS's Bash 3.2.
    script = DEPLOY.read_text().replace("$EUID == 0 && $(uname -s) == Linux", "1 == 1")
    script = script.replace("/proc/self/fd/9", "$site/deploy.lock")
    script = (
        script.replace("set -euo", "set -eo")
        .replace("${roles:1:-1}", "${roles:1:${#roles}-2}")
        .replace("ln -sfnT", "ln -sfn")
    )
    (tmp_path / "deploy.lock").touch()
    (new / "deploy.sh").write_text(HOST + script)

    def run(*args, legacy=False, ready=0):
        env = {
            "PATH": os.environ["PATH"],
            "DIGEST": DIGEST,
            "READY": str(ready),
            "MOSS_SITE_DIR": str(tmp_path),
            "MOSS_DEPLOY_LOCK_HELD": "1",
            "MOSS_UPGRADE_OUTER_COMMIT": "1",
        }
        if not legacy:
            env["MOSS_SITE_UPGRADE_BACKUP_ID"] = "snapshot"
            if "--migrate-only" not in args and "--defer-init" not in args:
                env["MOSS_SITE_MIGRATED"] = "1"
        result = subprocess.run(
            ["bash", new / "deploy.sh", "--install-dir", tmp_path, "--role", *args],
            cwd=tmp_path,
            env=env,
            stdin=subprocess.DEVNULL,
            text=True,
            capture_output=True,
            timeout=10,
        )
        assert (tmp_path / "current").resolve() == old
        return result, (tmp_path / "events").read_text()

    return run


@pytest.mark.parametrize("args", [("control",), ("web",), ("worker", "--node", "a")])
def test_legacy_bundle_preserves_journal_before_migration_or_start(tmp_path, deploy, args):
    result, events = deploy(*args, legacy=True)
    assert result.returncode == 75 and "upgrade.sh --site" in result.stderr, result
    assert (tmp_path / ".upgrade-state").read_text() == JOURNAL
    assert all(line.startswith(("compose version", "info ")) for line in events.splitlines())


def test_first_activation_preserves_local_script_then_installs_verify_link(tmp_path):
    release = tmp_path / "release"
    release.mkdir()
    for name in ("deploy", "init", "start", "stop", "status", "upgrade", "verify"):
        (release / f"{name}.sh").touch(mode=0o755)
    driver = r"""
source "$1"
# macOS lacks GNU ln -T and mv -T.
ln() { command ln "${1%T}" "$2" "$3"; }
mv() { command mv -f "$3" "$4"; }
activate_release "$PWD" "$PWD" "$PWD/release"
"""
    command = ["bash", "-ec", driver, "driver", DEPLOY.with_name("lifecycle.sh")]
    entry = tmp_path / "verify.sh"
    entry.write_text("local script")
    result = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, timeout=10)
    assert result.returncode != 0 and "Refusing to replace" in result.stderr
    assert entry.read_text() == "local script"
    assert not (tmp_path / "current").is_symlink()
    entry.rename(tmp_path / "local.sh")
    subprocess.run(command, cwd=tmp_path, check=True, timeout=10)
    assert entry.is_symlink() and entry.resolve() == release / "verify.sh"


def test_old_driver_activation_path_still_links_verify_script(tmp_path, deploy):
    # A v0.0.19-era lifecycle.sh links only the six original scripts when it
    # activates, so the new deploy.sh must link verify.sh itself.
    (tmp_path / "releases/v0.0.19/site_upgrade.sh").touch()
    verify = tmp_path / "releases/v0.0.20/verify.sh"
    verify.write_text("#!/usr/bin/env bash\necho verified\n")
    verify.chmod(0o755)
    result, _ = deploy("control", legacy=True)
    assert result.returncode == 0, result
    assert (tmp_path / "verify.sh").is_symlink()
    assert os.readlink(tmp_path / "verify.sh") == "current/verify.sh"
    (tmp_path / "current").unlink()
    (tmp_path / "current").symlink_to(verify.parent)
    assert subprocess.check_output([tmp_path / "verify.sh"], text=True).strip() == "verified"


def test_root_recovery_uses_installed_tools_without_root_bundle(tmp_path, deploy):
    (tmp_path / "current").unlink()
    (tmp_path / ".upgrade-state").unlink()
    release = tmp_path / "releases/v0.0.20"
    (tmp_path / "VERSION").write_text(release.name)
    (tmp_path / ".active-version").write_text(release.name)
    (tmp_path / "installed.json").write_text('["worker-a"]')
    (tmp_path / "docker-compose.yml").write_text("{}")
    (tmp_path / "local_start.sh").write_text(DEPLOY.with_name("local_start.sh").read_text())
    (tmp_path / "lifecycle.sh").write_text(
        (release / "lifecycle.sh").read_text()
        + '\nactivate_release() { [[ $3 == "$PWD/releases/v0.0.20" ]]; }\n'
    )
    (tmp_path / "deploy.sh").write_text((release / "deploy.sh").read_text())
    result = subprocess.run(
        [
            "bash",
            tmp_path / "deploy.sh",
            "recover-worker",
            "--node",
            "worker-a",
            "--incarnation",
            "test",
        ],
        cwd=tmp_path,
        env={"PATH": os.environ["PATH"], "DIGEST": DIGEST, "READY": "0"},
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    events = (tmp_path / "events").read_text()
    assert f"{release}:/bundle:ro" in events
    assert "confirm-stop --node worker-a --incarnation test" in events


def test_old_driver_rejects_foreign_verify_link_before_start(tmp_path, deploy):
    (tmp_path / "releases/v0.0.19/site_upgrade.sh").touch()
    entry = tmp_path / "verify.sh"
    entry.symlink_to("local/verify.sh")
    result, events = deploy("control", legacy=True)
    assert result.returncode != 0 and "Refusing to replace" in result.stderr
    assert os.readlink(entry) == "local/verify.sh"
    assert " up " not in events
    assert (tmp_path / ".upgrade-state").read_text() == JOURNAL


def test_site_control_prepares_before_migrating_without_start(deploy):
    result, events = deploy("control", "--migrate-only")
    assert result.returncode == 0, result
    prepare = f"initialize /migration/site_migration.py prepare {IDENTITY}"
    assert events.index("--check-site") < events.index(prepare) < events.index("im-migrate")
    assert events.index("im-migrate") < events.index("/initialize.py --migrate-only")
    assert " up " not in events and " ready " not in events


def test_site_deferred_worker_only_renders(deploy):
    result, events = deploy("worker", "--node", "a", "--defer-init")
    assert result.returncode == 0 and "waiting_init" in result.stdout, result
    assert "manage.py render worker a" in events
    assert all(op not in events for op in ("site_migration.py", "initialize.py", " up "))


@pytest.mark.parametrize("ready", [0, 75])
@pytest.mark.parametrize(
    ("args", "service"),
    [(("control",), "initialize"), (("worker", "--node", "a"), "migration_a"), (("web",), "web")],
)
def test_site_restore_requires_ready(deploy, args, service, ready):
    result, events = deploy(*args, ready=ready)
    assert result.returncode == ready, result
    check = f"--entrypoint python {service} /migration/site_migration.py ready {IDENTITY}"
    assert check in events
    if ready:
        assert " up " not in events
    else:
        assert events.index(check) < events.index(" up ")
