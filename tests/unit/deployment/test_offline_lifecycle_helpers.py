"""Exercise the real lifecycle.sh helpers with a stubbed image-check binary."""

import gzip
import os
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Offline installer uses Bash")
OFFLINE = Path(__file__).resolve().parents[3] / "docker/enterprise/offline"
ID = "sha256:" + "c" * 64


@pytest.mark.parametrize("old_layout", [True, False])
def test_activate_real_entries_and_replay(tmp_path, old_layout):
    old = tmp_path / "releases/v0.0.19"
    release = tmp_path / "releases/v0.0.20"
    old.mkdir(parents=True)
    (release / "compose").mkdir(parents=True)
    (release / "compose/local_config.py").touch()
    if old_layout:
        (tmp_path / "current").symlink_to(old)
    for item in ("start.sh", "stop.sh", "lifecycle.sh", "verify.sh", "VERSION"):
        target = release / item
        target.write_text("v0.0.20\n")
        target.chmod(0o755)
        if old_layout:
            (old / item).write_text("v0.0.19\n")
            if item != "VERSION":
                (tmp_path / item).symlink_to("current/" + item)
        else:
            (tmp_path / item).write_text(target.read_text())
    driver = r"""
set -eo pipefail
source "$1/lifecycle.sh"
mv() { command mv -f "${@: -2}"; }
for i in 1 2; do
  activate_release "$PWD" "$PWD" "$PWD/releases/v0.0.20"
  [[ $(active_release "$PWD") == "$PWD/releases/v0.0.20" ]]
done
"""
    subprocess.run(["bash", "-c", driver, "driver", OFFLINE], cwd=tmp_path, check=True, timeout=10)
    assert not (tmp_path / "current").is_symlink()
    assert (tmp_path / ".active-version").read_text() == "v0.0.20\n"
    for name in ("start.sh", "stop.sh", "lifecycle.sh", "verify.sh", "VERSION"):
        assert not (tmp_path / name).is_symlink()
        assert (tmp_path / name).read_text() == "v0.0.20\n"
    (tmp_path / "VERSION").write_text("v0.0.21\n")
    next_release = tmp_path / "releases/v0.0.21"
    (next_release / "compose").mkdir(parents=True)
    (next_release / "compose/local_config.py").touch()
    for name in ("start.sh", "stop.sh", "lifecycle.sh", "verify.sh", "VERSION"):
        (next_release / name).write_text("v0.0.21\n")
        (next_release / name).chmod(0o755)
    replay = r"""
set -eo pipefail
source "$1/lifecycle.sh"
mv() { command mv -f "${@: -2}"; }
[[ $(active_release "$PWD") == "$PWD/releases/v0.0.20" ]]
if (activate_release "$PWD" "$PWD" "$PWD/releases/v0.0.20"); then exit 2; fi
[[ $(cat VERSION) == v0.0.21 && $(cat .active-version) == v0.0.20 ]]
activate_release "$PWD" "$PWD" "$PWD/releases/v0.0.21"
[[ $(active_release "$PWD") == "$PWD/releases/v0.0.21" ]]
"""
    subprocess.run(
        ["bash", "-c", replay, "driver", OFFLINE],
        cwd=tmp_path,
        check=True,
        timeout=10,
    )


def test_upgrade_rejects_legacy_bundle_before_docker(tmp_path):
    result = subprocess.run(
        [
            "bash",
            "-c",
            'source "$1/lifecycle.sh"; lifecycle_main upgrade --bundle /tmp/archive',
            "driver",
            OFFLINE,
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode and "已停用 --bundle" in result.stderr and "--site" in result.stderr


@pytest.mark.parametrize(
    "installed,journal,signal",
    [
        ("worker-a", "worker-a", False),
        ("worker-a", "control worker-a", False),
        ("control", "worker-a", False),
        ("web\ncontrol", "web control", True),
    ],
)
def test_busy_abort_requires_local_control(tmp_path, installed, journal, signal):
    root = tmp_path / "installed"
    root.mkdir()
    for name in ("installed.json", "VERSION", "site.fingerprint", ".env"):
        (root / name).write_text("installed")
    digest = "d" * 64
    (root / ".upgrade-state").write_text(f"stop {digest} {journal}\n")
    (root / ".upgrade-backup").write_text(f"{digest} batch\n")
    bundle = tmp_path / "bundle"
    (bundle / "compose").mkdir(parents=True)
    for name in (
        "site_upgrade.sh",
        "upgrade_files.sh",
        "compose/image-check",
        "compose/upgrade_host.py",
        "compose/legacy_config.py",
        "compose/upgrade_sync.py",
        "compose/upgrade_database.py",
        "compose/site_backup.py",
        "compose/site_migration.py",
        "compose/migrate_resources.py",
    ):
        (bundle / name).write_text("tool")
    script = (
        (OFFLINE / "lifecycle.sh")
        .read_text()
        .replace("$EUID == 0 && $(uname -s) == Linux", "1 == 1")
    )
    driver = r"""
realpath() { echo "${!#}"; }
installed_roles() { printf "%s\n" "$INSTALLED"; }
sha256sum() { echo "$DIGEST SHA256SUMS"; }
flock() {
    if [[ $1 == -w ]]; then
        cp "$site/.upgrade-abort" "$site/observed-request"
    fi
    return 1
}
lifecycle_main upgrade --site --install-dir "$PWD/installed" --backup-id batch --abort
"""
    result = subprocess.run(
        ["bash", "-ec", script + driver, bundle / "upgrade.sh"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=10,
        env={**os.environ, "INSTALLED": installed, "DIGEST": digest},
    )
    assert result.returncode
    observed = root / "observed-request"
    if signal:
        assert "仍在执行" in result.stderr
        assert observed.read_text() == f"{digest} batch\n"
    else:
        assert "Control" in result.stderr
        assert not observed.exists()
    assert not (root / ".upgrade-abort").exists()
    assert (root / ".upgrade-state").exists()


def test_postgres_auth_error_never_waits_or_echoes_credentials(monkeypatch):
    from types import SimpleNamespace

    import psycopg

    monkeypatch.syspath_prepend(str(OFFLINE))
    import upgrade_host

    monkeypatch.setattr(upgrade_host.time, "sleep", lambda *_: pytest.fail("unexpected retry"))
    for error in (
        psycopg.errors.InvalidPassword("secret"),
        psycopg.OperationalError("password authentication failed for user secret"),
        psycopg.OperationalError("no pg_hba.conf entry for host secret"),
        psycopg.OperationalError("誤り secret", pgconn=SimpleNamespace(needs_password=True)),
        psycopg.OperationalError("SQLSTATE[28P01] Échec secret"),
        psycopg.OperationalError("指定されたホストの pg_hba.conf エントリがありません secret"),
    ):

        def reject(error=error):
            raise error

        with pytest.raises(SystemExit, match="认证失败") as raised:
            upgrade_host.retry_postgres(reject)
        assert "secret" not in str(raised.value)


def test_unclassified_postgres_error_reports_safe_timeout(monkeypatch):
    from types import SimpleNamespace

    import psycopg

    monkeypatch.syspath_prepend(str(OFFLINE))
    import upgrade_host

    assert not upgrade_host.is_auth_error(psycopg.errors.CannotConnectNow("pg_hba.conf"))
    assert not upgrade_host.is_auth_error(psycopg.OperationalError("port 28000 refused"))

    def unknown():
        raise psycopg.OperationalError(
            "Échec secret", pgconn=SimpleNamespace(needs_password=False, used_password=True)
        )

    with pytest.raises(SystemExit, match="超时.*网络.*账号密码.*访问策略") as raised:
        upgrade_host.retry_postgres(unknown, timeout=0)
    assert "secret" not in str(raised.value)


def test_stop_worker_only_does_not_stop_control_or_export(tmp_path):
    release = tmp_path / "releases/v0.0.20"
    release.mkdir(parents=True)
    (tmp_path / "VERSION").write_text("v0.0.20")
    (release / "VERSION").write_text("v0.0.20")
    (tmp_path / "installed.json").write_text('["control", "worker-a"]')
    (tmp_path / ".env").write_text("SITE_ID=office\n")
    (tmp_path / "docker-compose.yml").touch()
    script = (
        (OFFLINE / "lifecycle.sh")
        .read_text()
        .replace("$EUID == 0 && $(uname -s) == Linux", "1 == 1")
    )
    driver = r"""
flock() { :; }
realpath() { echo "${!#}"; }
installed_roles() { printf "control\nworker-a\n"; }
owned_containers() { [[ ${roles[*]} == "control worker-a" ]]; }
stop_workers() { echo "${workers[*]}"; }
service_id() { echo "unexpected stop" >&2; exit 1; }
docker() { echo "unexpected docker" >&2; exit 1; }
lifecycle_main stop --role worker --install-dir "$PWD"
"""
    result = subprocess.run(
        ["bash", "-ec", script + driver, "stop.sh"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "worker-a"


def test_legacy_conversion_preserves_only_local_database_access(monkeypatch):
    monkeypatch.syspath_prepend(str(OFFLINE))
    from upgrade_host import legacy_config

    settings = {
        "SITE_ID": "office",
        "DATA_ROOT": "/data/office",
        "PUBLIC_URL": "https://office.example.com",
        "CONTROL_ENDPOINT": "10.1.2.3:9100",
        "WEB_ENDPOINT": "10.1.2.4:9101",
        "IM_ENDPOINT": "10.1.2.5:9102",
        "CONTROL_URL": "https://edge.example.com",
        "PG_ENDPOINT": "10.1.2.6:5433",
        "WORKERS": {
            "one": {"id": "one", "ip": "10.1.2.7", "port": 9321, "sandbox_slots": 8},
            "two": {"id": "two", "ip": "10.1.2.8", "port": 9322, "sandbox_slots": 4},
        },
    }
    worker = legacy_config(settings, ["one"], [{"db": "business", "token": "private-token"}])
    assert b"ROLES=worker\n" in worker and b"WORKER_ID=one\n" in worker
    assert b"SANDBOX_SLOTS=8\n" in worker and b"DB_PORT=5433\n" in worker
    assert b"IM_DB_PASSWORD" not in worker and b"private-token" not in worker
    multiple = legacy_config(settings, ["web", "one", "two"], [{"db": "business"}])
    assert b"ROLES=web,worker\n" in multiple and b"WORKER_IDS=one,two\n" in multiple
    external = {"communication_pg": {"url": "postgresql://me:a%40b@db:5000/old?sslmode=require"}}
    im = legacy_config(settings, ["communication"], [external])
    assert b"IM_DB_PASSWORD=a@b\n" in im and b"\nDB_PASSWORD" not in im
    assert b"IM_DB_NAME=old\n" in im and b"sslmode=disable" not in im


def test_legacy_runtime_moves_root_configuration_to_internal_layout(tmp_path):
    (tmp_path / ".env").write_text("SITE_ID=office\nDATA_ROOT=/data/office\n")
    (tmp_path / "site.env").symlink_to(".env")
    (tmp_path / "config").mkdir()
    (tmp_path / "config/site.env").write_text("converted\n")
    driver = r"""
set -eu
source "$1/lifecycle.sh"
realpath() { echo "${!#}"; }
site=$PWD
settings=$site/.env
prepare_legacy_runtime "$settings"
retire_legacy_runtime_files
[[ -f $site/.runtime/issued.env && -f $site/.runtime/.env ]]
[[ ! -e $site/.env && ! -e $site/site.env ]]
[[ $(runtime_env_file "$site") == "$site/.runtime/.env" ]]
"""
    result = subprocess.run(
        ["bash", "-euc", driver, "driver", OFFLINE],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert (tmp_path / ".runtime/.env").read_text() == "SITE_ID=office\nDATA_ROOT=/data/office\n"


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
