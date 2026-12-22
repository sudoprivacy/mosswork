"""Exercise the native image checker without starting Docker or unverified images."""

import hashlib
import io
import json
import os
import runpy
import subprocess
import tarfile
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Linux offline installer uses Bash")
OFFLINE = Path(__file__).resolve().parents[3] / "docker/enterprise/offline"
TAG = "moss-offline/app:offline"
INDEX = "sha256:" + "f" * 64
CONFIG = b'{"os":"linux", "architecture":"amd64", "config":{"Env":["FOO=abc"]}}\n'
DIGEST = "sha256:" + hashlib.sha256(CONFIG).hexdigest()


@pytest.fixture(scope="module")
def checker(tmp_path_factory):
    binary = tmp_path_factory.mktemp("native") / "image-check"
    subprocess.run(
        ["go", "build", "-o", binary, OFFLINE / "image_check.go"], check=True, timeout=120
    )
    return binary


def saved_image(path, *, config=CONFIG, tag=TAG, duplicate=False, oci=True):
    hex_id = hashlib.sha256(config).hexdigest()
    name = f"blobs/sha256/{hex_id}" if oci else f"{hex_id}.json"
    entry = {"Config": name, "RepoTags": [tag], "Layers": ["layer.tar"]}
    with tarfile.open(path, "w") as archive:
        for key, data in [
            (name, config),
            ("layer.tar", b"layer"),
            ("manifest.json", json.dumps([entry] * (2 if duplicate else 1)).encode()),
        ]:
            item = tarfile.TarInfo(key)
            item.size = len(data)
            archive.addfile(item, io.BytesIO(data))


@pytest.fixture
def inspect_image(tmp_path, checker):
    (tmp_path / "images.tsv").write_text(f"app {TAG} {DIGEST}\n")
    docker = tmp_path / "docker"
    docker.write_text(
        """#!/bin/bash
set -eu
echo "$*" >> calls
case "$1 $2" in
  'image inspect')
    if [[ -n $FAIL ]]; then echo "$FAIL" >&2; exit 1; fi
    if [[ $TOGGLE == 1 ]]; then
      if [[ -e toggled ]]; then echo "$MOVED"; else touch toggled; echo "$IMAGE"; fi
    elif [[ -e drift ]]; then echo "$MOVED"; else echo "$IMAGE"; fi;;
  'image save')
    [[ $3 == '--platform=linux/amd64' && $4 == "$TAG" ]]
    if [[ $DRIFT == 1 ]]; then touch drift; fi
    cat image.tar
    exit "$SAVE_EXIT";;
  *) exit 42;;
esac
"""
    )
    docker.chmod(0o755)

    def inspect(*options, image_id=INDEX, arch="amd64", failure="", drift=False, save_exit=0):
        image = [{"Id": image_id, "Architecture": arch, "Os": "linux"}]
        return subprocess.run(
            [checker, "--cache", tmp_path / "cache", *options, "images.tsv", "app"],
            cwd=tmp_path,
            env={
                **os.environ,
                "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
                "FAIL": failure,
                "TAG": TAG,
                "IMAGE": json.dumps(image),
                "MOVED": json.dumps([{**image[0], "Id": DIGEST}]),
                "DRIFT": str(int(drift)),
                "SAVE_EXIT": str(save_exit),
                "TOGGLE": "0",
            },
            capture_output=True,
            text=True,
            timeout=10,
        )

    return inspect


@pytest.mark.parametrize("quote", ["", "'"])
def test_installed_roles_match_lifecycle_order_without_docker(
    tmp_path, checker, inspect_image, quote
):
    record = tmp_path / "installed.json"
    settings = tmp_path / ".env"
    record.write_text(
        json.dumps(["worker-a", "edge", "web", "worker-b", "control", "pg"], indent=2)
    )
    workers = '[{"id":"worker-b","port":19186},{"id":"unused"},{"id":"worker-a"}]'
    settings.write_text(f"SITE_ID=test\nWORKERS={quote}{workers}{quote}\nREVOKED_WORKERS=[]\n")
    expected = runpy.run_path(str(OFFLINE / "lifecycle_package.py"))["ordered_roles"](
        record, settings
    )
    result = subprocess.run(
        [checker, "--installed-roles", record, settings],
        cwd=tmp_path,
        env={"PATH": str(tmp_path)},
        text=True,
        capture_output=True,
        check=True,
        timeout=10,
    )
    assert result.stdout.splitlines() == expected
    assert not (tmp_path / "calls").exists()


@pytest.mark.parametrize(
    "roles,settings",
    [
        ("[control]", "WORKERS=[]"),
        ('{"control":true}', "WORKERS=[]"),
        ("[]", "WORKERS=[]"),
        ('["control",null]', "WORKERS=[]"),
        ('["control","control"]', "WORKERS=[]"),
        ('["unknown"]', "WORKERS=[]"),
        ('["web","bad id"]', 'WORKERS=[{"id":"bad id"}]'),
        ('["web"]', "REVOKED_WORKERS=[]"),
        ('["web"]', "WORKERS=null"),
        ('["web"]', "WORKERS=not-json"),
        ('["web"]', 'WORKERS=[{"ID":"worker-a"}]'),
        ('["web"]', 'WORKERS=[{"id":"control"}]'),
        ('["web"]', 'WORKERS=[{"id":"initialize"}]'),
        ('["web"]', 'WORKERS=[{"id":"im-migrate"}]'),
        ('["web"]', 'WORKERS=[{"id":"a"},{"id":"a"}]'),
    ],
)
def test_installed_roles_reject_invalid_inputs(tmp_path, checker, inspect_image, roles, settings):
    (tmp_path / "installed.json").write_text(roles)
    (tmp_path / ".env").write_text(settings)
    result = subprocess.run(
        [checker, "--installed-roles", "installed.json", ".env"],
        cwd=tmp_path,
        env={"PATH": str(tmp_path)},
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert result.returncode != 0 and result.stderr and not result.stdout
    assert not (tmp_path / "calls").exists()


def test_direct_id_and_missing_are_distinct_from_inspect_failure(tmp_path, inspect_image):
    assert inspect_image(image_id=DIGEST).stdout.strip() == DIGEST
    assert inspect_image(image_id=DIGEST, arch="arm64").returncode != 0
    missing = f"Error response from daemon: No such image: {TAG}"
    assert inspect_image(failure=missing).returncode != 0
    result = inspect_image("--optional", failure=missing)
    assert result.returncode == 0 and not result.stdout
    assert inspect_image("--optional", failure="permission denied").returncode != 0
    assert "image save" not in (tmp_path / "calls").read_text()


@pytest.mark.parametrize("oci", [True, False])
def test_archive_digest_and_index_reuse(checker, tmp_path, inspect_image, oci):
    archive = tmp_path / "image.tar"
    saved_image(archive, tag="docker.io/" + TAG if oci else TAG, oci=oci)
    with archive.open("rb") as stream:
        result = subprocess.run(
            [checker, "--archive", TAG], stdin=stream, text=True, capture_output=True, check=True
        )
    assert result.stdout.strip() == DIGEST
    assert inspect_image().stdout.strip() == INDEX
    archive.unlink()
    assert inspect_image("--running", DIGEST).stdout.strip() == INDEX
    assert inspect_image("--running", INDEX).stdout.strip() == INDEX
    assert inspect_image("--running", "sha256:" + "e" * 64).returncode != 0
    assert (tmp_path / "calls").read_text().count("image save") == 1
    assert inspect_image(image_id="sha256:" + "e" * 64).returncode != 0


@pytest.mark.parametrize("fault", ["config", "arch", "tag", "duplicate", "drift", "save"])
def test_refuse_conflict_or_incomplete_verification(tmp_path, inspect_image, fault):
    saved_image(
        tmp_path / "image.tar",
        config=CONFIG.replace(b"abc", b"bad")
        if fault == "config"
        else CONFIG.replace(b"amd64", b"arm64")
        if fault == "arch"
        else CONFIG,
        tag=TAG + "x" if fault == "tag" else TAG,
        duplicate=fault == "duplicate",
    )
    result = inspect_image("--optional", drift=fault == "drift", save_exit=int(fault == "save"))
    assert result.returncode != 0 and not result.stdout
    assert not (tmp_path / "cache").exists()
    assert "image save" in (tmp_path / "calls").read_text()


def test_fast_mode_never_exports_and_receipt_from_archive_verifies(
    tmp_path, inspect_image, checker
):
    # Fast mode refuses an unverified tag instead of running docker image save.
    result = inspect_image("--fast")
    assert result.returncode != 0 and not result.stdout
    assert "image save" not in (tmp_path / "calls").read_text()
    missing = f"Error response from daemon: No such image: {TAG}"
    assert inspect_image("--fast", "--optional", failure=missing).returncode == 0

    # The archive docker load just consumed is enough to record a receipt.
    archive = tmp_path / "image.tar"
    saved_image(archive)
    with archive.open("rb") as stream:
        result = subprocess.run(
            [
                checker,
                "--cache",
                tmp_path / "cache",
                "--verify-archive",
                "-",
                "images.tsv",
                "app",
            ],
            cwd=tmp_path,
            stdin=stream,
            env={
                **os.environ,
                "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
                "IMAGE": json.dumps([{"Id": INDEX, "Architecture": "amd64", "Os": "linux"}]),
                "FAIL": "",
                "MOVED": "",
                "DRIFT": "0",
                "SAVE_EXIT": "0",
                "TOGGLE": "0",
            },
            capture_output=True,
            text=True,
            timeout=10,
        )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == INDEX
    assert "image save" not in (tmp_path / "calls").read_text()
    assert inspect_image("--fast").stdout.strip() == INDEX
    assert "image save" not in (tmp_path / "calls").read_text()


def _verify_archive(tmp_path, checker, **env_overrides):
    saved_image(tmp_path / "image.tar")
    image = [{"Id": INDEX, "Architecture": "amd64", "Os": "linux"}]
    with (tmp_path / "image.tar").open("rb") as stream:
        return subprocess.run(
            [checker, "--cache", tmp_path / "cache", "--verify-archive", "-", "images.tsv", "app"],
            cwd=tmp_path,
            stdin=stream,
            env={
                **os.environ,
                "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
                "IMAGE": json.dumps(image),
                "MOVED": json.dumps([{**image[0], "Id": DIGEST}]),
                "FAIL": "",
                "DRIFT": "0",
                "SAVE_EXIT": "0",
                "TOGGLE": "0",
                **env_overrides,
            },
            capture_output=True,
            text=True,
            timeout=10,
        )


def test_verify_archive_refuses_tag_changed_during_verification(tmp_path, inspect_image, checker):
    result = _verify_archive(tmp_path, checker, TOGGLE="1")
    assert result.returncode != 0 and "tag changed" in result.stderr
    assert not (tmp_path / "cache").exists()


def test_receipt_write_failure_is_reported(tmp_path, inspect_image, checker):
    saved_image(tmp_path / "image.tar")
    (tmp_path / "cache").write_text("not a directory")
    slow = inspect_image()
    assert slow.returncode != 0 and "receipt" in slow.stderr
    archive = _verify_archive(tmp_path, checker)
    assert archive.returncode != 0 and "receipt" in archive.stderr


def test_lifecycle_verified_or_record_verifies_each_image_combination_once(
    tmp_path, inspect_image, checker
):
    """Same (actual image ID, expected config digest) is fully verified once via lifecycle.sh."""
    saved_image(tmp_path / "image.tar")
    (tmp_path / "release/compose").mkdir(parents=True)
    (tmp_path / "site").mkdir()
    (tmp_path / "release/images.tsv").write_text(f"app {TAG} {DIGEST}\n")
    (tmp_path / "release/compose/image-check").symlink_to(checker)
    driver = r"""
set -eu
source "$1/lifecycle.sh"
base=$PWD/release
site=$PWD/site
verified_or_record release app
"""
    env = {
        **os.environ,
        "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
        "IMAGE": json.dumps([{"Id": INDEX, "Architecture": "amd64", "Os": "linux"}]),
        "MOVED": "",
        "TAG": TAG,
        "DRIFT": "0",
        "SAVE_EXIT": "0",
        "TOGGLE": "0",
        "FAIL": "",
    }
    first = subprocess.run(
        ["bash", "-c", driver, "driver", OFFLINE],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert first.returncode == 0, first.stderr
    assert first.stdout.strip() == INDEX
    assert (tmp_path / "calls").read_text().count("image save") == 1
    second = subprocess.run(
        ["bash", "-c", driver, "driver", OFFLINE],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert second.returncode == 0, second.stderr
    assert second.stdout.strip() == INDEX
    assert (tmp_path / "calls").read_text().count("image save") == 1
    # A different expected digest is a different combination and is verified again.
    (tmp_path / "release/images.tsv").write_text(f"app {TAG} sha256:{'e' * 64}\n")
    third = subprocess.run(
        ["bash", "-c", driver, "driver", OFFLINE],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert third.returncode != 0
    assert (tmp_path / "calls").read_text().count("image save") == 2
