"""Exercise local upgrade archives using the real filesystem and a fake Docker daemon."""

import os
import subprocess
import tarfile
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Bash offline installer")
SCRIPT = Path(__file__).resolve().parents[3] / "docker/enterprise/offline/upgrade_files.sh"
VOLUME = "mosswork_workspace_" + "a" * 24
OTHER = "mosswork_workspace_" + "b" * 24
DRIVER = r"""
set -eo pipefail
if ((BASH_VERSINFO[0] >= 5)); then set -u; fi
source "$1"
die() { echo "$*" >&2; exit 1; }
prefix=$PWD
site=$PWD
settings=$site/.env
roles=(pg control communication a)
workers=(a)
if [[ $2 == legacy ]]; then
    settings=$site/site.env
    roles=(pg control communication)
    workers=()
fi
backup_id=snapshot
project=moss-office
backup_dir=$site/upgrade-backups/$backup_id
docker() {
    echo "$*" >> calls
    if [[ $1 == info ]]; then echo "$PWD/docker"; return; fi
    [[ $1 == volume && $2 == inspect && $4 == *mosswork.agent.id* ]] || return 1
    echo "$5 local plain $OWNER $PWD/docker/volumes/$5/_data"
}
tar() {
    if [[ $* == *data.tar.gz* && $FAULT == tar ]]; then return 42; fi
    command tar "$@"
}
site_task() { [[ $1 == volumes ]] && cat "$backup_dir/volumes.tsv"; }
if [[ $FAULT == scan-* ]]; then
    uname() { echo Linux; }
    find() {
        if [[ $1 == --version ]]; then echo 'find (GNU findutils)'; return; fi
        if [[ $* == *-maxdepth* ]]; then command find "$@"; return; fi
        [[ " $* " == *" -ignore_readdir_race "* ]] || return 1
        if [[ $1 == */_data ]]; then
            case $FAULT in
                scan-denied) echo 'Permission denied' >&2; return 1;;
                scan-missing) mv "$1" "$1.moved";;
            esac
        fi
        echo 1024
    }
fi
if [[ $FAULT == estimate || $FAULT == scan-* ]]; then
    backup_site_files --estimate
else
    backup_site_files
fi
"""


def write(file, text):
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(text)
    file.chmod(0o600)


@pytest.fixture
def run(tmp_path):
    root = tmp_path.resolve()
    data = root / "data"
    marker = "c" * 64 + "\n"
    write(root / ".env", f"SITE_ID=office\nDATA_ROOT={data}\n")
    write(root / "installed.json", '["pg","control","communication","a"]')
    write(root / "site.fingerprint", marker)
    write(root / "docker-compose.yml", "services: {}")
    write(root / "enrollment/outbox/a.tar", "secret")
    write(root / ".stopped-a", "proof")
    for entry in (".active-version", ".installed", ".initialized-v0.0.19"):
        write(root / entry, "v0.0.19")
    write(data / ".moss-site", marker)
    write(data / "pg/data/PG_VERSION", "16")
    for role, part in (("a", "app"), ("control", "app"), ("communication", "media")):
        write(data / role / part / ".moss-volume", marker + role)
    write(data / "control/app/backups/old.zip", "nested")
    write(data / "a/app/original", "resource")
    write(root / f"docker/volumes/{VOLUME}/_data/doc", "workspace")
    (root / f"docker/volumes/{VOLUME}/_data/link").symlink_to(root / ".env")
    batch = root / "upgrade-backups/snapshot"
    write(batch / "volumes.tsv", f"a\t{VOLUME}\tagent1\nb\t{OTHER}\tagent2\n")

    def invoke(fault="", owner="agent1"):
        return subprocess.run(
            ["bash", "-c", DRIVER, "driver", SCRIPT, fault],
            env={"PATH": os.environ["PATH"], "OWNER": owner, "FAULT": fault},
            cwd=root,
            capture_output=True,
            text=True,
            timeout=10,
        )

    return invoke, batch


def test_estimate_tolerates_vanishing_entries_but_requires_readable_roots(run):
    invoke, batch = run
    result = invoke("scan-race")
    assert result.returncode == 0, result.stderr
    assert int(result.stdout) > 0
    result = invoke("scan-denied")
    assert result.returncode and "Permission denied" in result.stderr
    assert "读取权限" in result.stderr and "重试预检" in result.stderr
    result = invoke("scan-missing")
    assert result.returncode and "备份来源已消失" in result.stderr
    assert not (batch / "files").exists()


def test_estimate_includes_local_workspace_and_excludes_pgdata_and_nested_backups(run, tmp_path):
    invoke, batch = run
    root = tmp_path.resolve()

    def estimate():
        result = invoke("estimate")
        assert result.returncode == 0, result.stderr
        return int(result.stdout)

    initial = estimate()
    for path in ("data/pg/data/large", "data/control/app/backups/large"):
        with (root / path).open("wb") as stream:
            stream.truncate(64 * 1024**2)
    assert estimate() == initial
    for path in ("data/communication/media/msg", f"docker/volumes/{VOLUME}/_data/big"):
        with (root / path).open("wb") as stream:
            stream.truncate(32 * 1024**2)
    assert estimate() >= initial + 64 * 1024
    assert OTHER not in (root / "calls").read_text()
    assert list(batch.iterdir()) == [batch / "volumes.tsv"]
    assert invoke("estimate", owner="wrong").returncode != 0


def test_stopped_files_recoverable_and_idempotent(run, tmp_path):
    invoke, batch = run
    result = invoke()
    assert result.returncode == 0, result.stderr
    files = batch / "files"
    assert files.stat().st_mode & 0o777 == 0o700
    with tarfile.open(files / "site.tar.gz") as site:
        assert site.getmember("enrollment/outbox/a.tar").mode == 0o600
        assert {".active-version", ".installed", ".initialized-v0.0.19"} <= set(site.getnames())
        assert {"installed.json", ".env", "docker-compose.yml", ".stopped-a"} <= set(
            site.getnames()
        )
        assert not any("upgrade-backups" in name for name in site.getnames())
    with tarfile.open(files / "data.tar.gz") as data:
        assert data.extractfile("a/app/original").read() == b"resource"
        assert "communication/media/.moss-volume" in data.getnames()
        assert not any("pg/data" in name or "app/backups" in name for name in data.getnames())
    with tarfile.open(files / f"volume-{VOLUME}.tar.gz") as workspace:
        assert workspace.extractfile("./doc").read() == b"workspace"
        assert workspace.getmember("./link").issym()
    assert OTHER not in (tmp_path / "calls").read_text()
    before = (files / "SHA256SUMS").read_bytes()
    write(tmp_path / "data/a/app/original", "new data")
    assert invoke().returncode == 0
    assert (files / "SHA256SUMS").read_bytes() == before
    write(files / "data.tar.gz", "broken")
    assert invoke().returncode != 0
    assert (files / "data.tar.gz").read_text() == "broken"


@pytest.mark.parametrize("link,target", [(".env", "site.env"), ("site.env", ".env")])
def test_backup_preserves_old_site_alias_in_either_direction(run, tmp_path, link, target):
    invoke, batch = run
    if target == "site.env":
        (tmp_path / ".env").rename(tmp_path / target)
    (tmp_path / link).symlink_to(target)
    assert invoke("estimate").returncode == 0
    result = invoke()
    assert result.returncode == 0, result.stderr
    with tarfile.open(batch / "files/site.tar.gz") as archive:
        assert archive.getmember(link).linkname == target
        assert archive.getmember(target).isfile()


def test_backup_does_not_follow_external_config_alias(run, tmp_path):
    invoke, _ = run
    (tmp_path / "site.env").symlink_to("../other-site/.env")
    for action in ("estimate", ""):
        result = invoke(action)
        assert result.returncode and "Unexpected configuration link" in result.stderr


def test_old_compose_without_local_worker(run, tmp_path):
    invoke, batch = run
    (tmp_path / ".env").rename(tmp_path / "site.env")
    (tmp_path / "docker-compose.yml").rename(tmp_path / "compose.json")
    result = invoke("legacy")
    assert result.returncode == 0, result.stderr
    with tarfile.open(batch / "files/site.tar.gz") as site:
        assert {"site.env", "compose.json"} <= set(site.getnames())
    assert not (tmp_path / "calls").exists()


@pytest.mark.parametrize("fault", ["missing", "link", "role", "owner", "inventory", "tar"])
def test_refuse_invalid_or_incomplete_backup(run, tmp_path, fault):
    invoke, batch = run
    mount = tmp_path / f"docker/volumes/{VOLUME}/_data"
    if fault == "missing":
        mount.rename(mount.with_name("lost"))
    elif fault == "link":
        mount.rename(mount.with_name("lost"))
        mount.symlink_to(tmp_path)
    elif fault == "role":
        write(tmp_path / "data/control/app/.moss-volume", "other site")
    elif fault == "inventory":
        write(batch / "volumes.tsv", "a\t../outside\tagent1\n")
    result = invoke(fault, owner="outsider" if fault == "owner" else "agent1")
    assert result.returncode != 0
    assert list(batch.iterdir()) == [batch / "volumes.tsv"]
    if fault == "tar":
        assert result.returncode == 42
        assert invoke().returncode == 0
