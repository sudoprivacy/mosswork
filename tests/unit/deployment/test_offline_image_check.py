"""Exercise the native image checker without starting Docker or unverified images."""

import hashlib
import io
import json
import os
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
    if [[ -e drift ]]; then echo "$MOVED"; else echo "$IMAGE"; fi;;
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
            },
            capture_output=True,
            text=True,
            timeout=10,
        )

    return inspect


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
