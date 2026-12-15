"""Run the shell installer with local release files and a fake Docker CLI."""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Installer requires a POSIX shell")
TAG = "v1.0.1b2"
DEPLOY = f"moss-server-deploy-{TAG}.tar.gz"
CLIENT_UPDATES = f"mosswork-client-updates-{TAG}.tar.gz"
TEMPLATE = Path(__file__).resolve().parents[3] / "scripts/install-moss-server.sh"


@pytest.fixture
def installer(tmp_path):
    downloads = tmp_path / "release files"
    downloads.mkdir()
    with tarfile.open(downloads / DEPLOY, "w:gz") as bundle:
        data = b'#!/bin/sh\nprintf \'%s\\n\' "$@" > "$INSTALLER_TEST_ROOT/deployed.args"\n'
        data += (
            b'if [ -f "${0%/*}/desktop-clients/update.exe" ]; then\n'
            b'  read -r payload < "${0%/*}/desktop-clients/update.exe"\n'
            b'  printf \'%s\\n\' "$payload" > "$INSTALLER_TEST_ROOT/deployed.update"\n'
            b"fi\n"
        )
        member = tarfile.TarInfo("moss-server/deploy.sh")
        member.size = len(data)
        member.mode = 0o755
        bundle.addfile(member, io.BytesIO(data))
    (downloads / f"moss-server-images-{TAG}-linux-amd64.tar.gz").write_bytes(
        b"docker image archive"
    )
    (downloads / "SHA256SUMS.txt").write_text(
        "".join(
            f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}\n"
            for path in sorted(downloads.glob("*.tar.gz"))
        )
    )
    binaries = tmp_path / "bin"
    binaries.mkdir()
    # Restrict PATH so an offline run can prove curl is not required.
    for name in ("bash", "cat", "tar", "gzip", "sha256sum", "awk", "cut", "rm", "mktemp"):
        executable = shutil.which(name)
        assert executable is not None, f"Installer test requires {name}"
        (binaries / name).symlink_to(executable)
    dispatcher = (
        f"#!{sys.executable}\n"
        + r"""
import json, os, pathlib, shutil, sys
name = pathlib.Path(sys.argv[0]).name
args = sys.argv[1:]
root = pathlib.Path(os.environ['INSTALLER_TEST_ROOT'])
if name == 'uname':
    print(os.environ['INSTALLER_TEST_MACHINE'] if args == ['-m'] else 'Linux')
elif name == 'id':
    print('0')
elif name == 'docker':
    if args[:2] == ['image', 'load']:
        if os.environ.get('INSTALLER_TEST_FAIL_LOAD') == '1':
            raise SystemExit('Image import failed')
        payload = pathlib.Path(args[args.index('--input') + 1])
        assert payload.read_bytes() == b'docker image archive'
        (root / 'loaded.txt').write_text(str(payload))
    elif args not in (['info'], ['compose', 'version']):
        raise SystemExit(f'Unexpected Docker operation: {args}')
elif name == 'curl':
    with (root / 'requests.jsonl').open('a') as stream:
        stream.write(json.dumps(args) + '\n')
    if os.environ.get('INSTALLER_TEST_NO_NETWORK') == '1':
        raise SystemExit('Offline installation attempted a network request')
    url = next(arg for arg in args if arg.startswith('https://'))
    if '/releases/latest' in url:
        raise SystemExit('Pinned installer must never resolve latest')
    shutil.copyfile(root / 'release files' / url.rsplit('/', 1)[1], args[args.index('-o') + 1])
"""
    )
    for name in ("uname", "id", "docker", "curl"):
        binary = binaries / name
        binary.write_text(dispatcher)
        binary.chmod(0o755)
    script = tmp_path / "install.sh"
    script.write_text(TEMPLATE.read_text().replace("@@MOSSWORK_RELEASE_TAG@@", TAG))
    temporary = tmp_path / "temporary"
    temporary.mkdir()

    def run(*arguments, machine="x86_64", fail_load=False, no_network=True):
        before = {path.name: path.read_bytes() for path in downloads.iterdir()}
        env = {key: value for key, value in os.environ.items() if not key.startswith("MOSSWORK_")}
        result = subprocess.run(
            [str(binaries / "bash"), str(script), *arguments],
            cwd=downloads,
            env={
                **env,
                "PATH": str(binaries),
                "INSTALLER_TEST_ROOT": str(tmp_path),
                "TMPDIR": str(temporary),
                "INSTALLER_TEST_MACHINE": machine,
                "INSTALLER_TEST_FAIL_LOAD": "1" if fail_load else "0",
                "INSTALLER_TEST_NO_NETWORK": "1" if no_network else "0",
            },
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert not list(temporary.iterdir()), "Installer must clean up its temporary files"
        assert before == {path.name: path.read_bytes() for path in downloads.iterdir()}
        if no_network:
            assert not (tmp_path / "requests.jsonl").exists()
        return result

    return downloads, script, run


@pytest.mark.parametrize(
    ("mode", "cos_zip"),
    [
        ("whole", False),
        ("split", False),
        ("missing-client", False),
        ("whole", True),
        ("split", True),
    ],
)
def test_branch_artifact_runs_with_the_offline_installer(tmp_path, installer, mode, cos_zip):
    downloads, script, install = installer
    runner = tmp_path / "runner"
    images, clients, assets = (runner / name for name in ("images", "clients", "assets"))
    for folder in (images, clients, assets):
        folder.mkdir(parents=True)
    root = TEMPLATE.parents[1]
    (runner / "source").symlink_to(root, target_is_directory=True)
    shutil.copy2(script, assets / "install-moss-server.sh")
    (downloads / DEPLOY).rename(images / DEPLOY)
    app = f"moss-server-images-{TAG}-linux-amd64.tar.gz"
    (downloads / app).rename(images / app)
    postgres = app.replace("-images-", "-postgres-")
    shutil.copy2(images / app, images / postgres)
    if mode == "split":
        (images / app).unlink()
        (images / f"{app}.parts").write_text("2\n")
        (images / f"{app}.part000").write_bytes(b"docker image ")
        (images / f"{app}.part001").write_bytes(b"archive")
    exe = f"mosswork-company-windows-amd64-{TAG[1:]}.exe"
    dmg = f"mosswork-company-macos-arm64-{TAG[1:]}.dmg"
    (clients / exe).write_bytes(b"windows")
    if mode != "missing-client":
        (clients / dmg).write_bytes(b"macos")
    shutil.copytree(images, runner / "installer")

    jobs = yaml.safe_load((root / ".github/workflows/mosswork-release.yml").read_bytes())["jobs"]
    assemble = next(
        s
        for s in jobs["bundle"]["steps"]
        if s.get("name") == "Assemble the branch offline installer"
    )
    result = subprocess.run(
        ["bash", "-c", assemble["run"]],
        env={
            **os.environ,
            "RUNNER_TEMP": str(runner),
            "RELEASE_TAG": TAG,
            "IMAGE_ARCH": "amd64",
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    if mode == "missing-client":
        assert result.returncode and dmg in result.stderr
        return
    assert result.returncode == 0, result.stderr
    expected_groups = {
        "scripts": {"install-moss-server.sh", "SHA256SUMS.txt"},
        "deploy": {DEPLOY},
        "images": {f"{app}.part000", f"{app}.part001", f"{app}.parts"}
        if mode == "split"
        else {app},
        "postgres": {postgres},
        "clients": {CLIENT_UPDATES},
    }
    delivered = {}
    for step in jobs["image"]["steps"] + jobs["bundle"]["steps"]:
        if step.get("uses") != "actions/upload-artifact@v4" or step.get("if") != assemble["if"]:
            continue
        artifact = step["with"]
        group = artifact["name"].split("-")[2]
        assert group not in delivered
        files = set()
        for pattern in artifact["path"].splitlines():
            matches = list(runner.glob(pattern.removeprefix("${{ runner.temp }}/")))
            assert matches, pattern
            for path in matches:
                shutil.copy2(path, downloads / path.name)
                files.add(path.name)
        delivered[group] = files
    assert delivered == expected_groups
    if cos_zip:
        artifacts = downloads.rename(tmp_path / "artifacts")
        output = tmp_path / "installer.zip"
        subprocess.run(
            [sys.executable, root / "tools/package_dev_installer.py", artifacts, TAG, output],
            check=True,
        )
        with zipfile.ZipFile(output) as bundle:
            assert sorted(bundle.namelist()) == sorted(
                ["install-moss-server.sh", DEPLOY, app, postgres, CLIENT_UPDATES, "SHA256SUMS.txt"]
            )
            bundle.extractall(downloads)
    sums = (downloads / "SHA256SUMS.txt").read_text().splitlines()
    assert {line.split("  ")[1] for line in sums} == {p.name for p in downloads.iterdir()} - {
        "SHA256SUMS.txt"
    }
    subprocess.run(["sha256sum", "--check", "SHA256SUMS.txt"], cwd=downloads, check=True)
    with tarfile.open(downloads / CLIENT_UPDATES) as bundle:
        assert bundle.extractfile(f"moss-server/desktop-clients/{exe}").read() == b"windows"
        assert bundle.extractfile(f"moss-server/desktop-clients/{dmg}").read() == b"macos"
    assert (downloads / "install-moss-server.sh").read_bytes() == script.read_bytes()
    result = install("--offline")
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "deployed.args").read_text().splitlines() == ["--version", TAG]

    (downloads / postgres).unlink()
    result = install("--offline", "--upgrade", "--install-dir", "/data/moss-server")
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "deployed.args").read_text().splitlines() == [
        "--version",
        TAG,
        "--upgrade",
        "--install-dir",
        "/data/moss-server",
    ]


@pytest.mark.parametrize("mode", ["online", "offline", "missing", "tampered"])
def test_release_installer_handles_separate_client_update_archive(installer, tmp_path, mode):
    downloads, _, run = installer
    updates = downloads / CLIENT_UPDATES
    data = b"complete client update\n"
    with tarfile.open(updates, "w:gz") as bundle:
        member = tarfile.TarInfo("moss-server/desktop-clients/update.exe")
        member.size = len(data)
        bundle.addfile(member, io.BytesIO(data))
    with (downloads / "SHA256SUMS.txt").open("a") as checksums:
        checksums.write(f"{hashlib.sha256(updates.read_bytes()).hexdigest()}  {updates.name}\n")
    if mode == "missing":
        updates.unlink()
    elif mode == "tampered":
        updates.write_bytes(b"changed")

    if mode == "online":
        result = run(no_network=False)
        requests = [
            json.loads(line) for line in (tmp_path / "requests.jsonl").read_text().splitlines()
        ]
        urls = [next(arg for arg in args if arg.startswith("https://")) for args in requests]
        assert sum(url.endswith(f"/{CLIENT_UPDATES}") for url in urls) == 1
    else:
        result = run("--offline")
    if mode in {"missing", "tampered"}:
        assert result.returncode != 0
        assert CLIENT_UPDATES in result.stderr
        assert not (tmp_path / "loaded.txt").exists()
        assert not (tmp_path / "deployed.args").exists()
    else:
        assert result.returncode == 0, result.stderr
        assert (tmp_path / "deployed.update").read_bytes() == data


def test_offline_installer_forwards_legacy_monitoring_flag(installer, tmp_path):
    _, _, run = installer
    result = run("--offline", "--upgrade", "--with-monitoring")
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "deployed.args").read_text().splitlines() == [
        "--version",
        TAG,
        "--upgrade",
        "--with-monitoring",
    ]


def test_release_deployment_archive_contains_monitoring_files(tmp_path):
    root = TEMPLATE.parents[1]
    (tmp_path / "images").mkdir()
    (tmp_path / "source").symlink_to(root, target_is_directory=True)
    workflow = yaml.safe_load((root / ".github/workflows/mosswork-release.yml").read_text())
    assemble = next(
        step
        for step in workflow["jobs"]["image"]["steps"]
        if step.get("name") == "Assemble the deployment archive"
    )
    result = subprocess.run(
        ["bash", "-c", assemble["run"]],
        env={**os.environ, "RUNNER_TEMP": str(tmp_path), "RELEASE_TAG": TAG},
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    with tarfile.open(tmp_path / "images" / DEPLOY) as archive:
        for name in (
            "compose.monitoring.yml",
            "compose.monitoring-release.yml",
            "monitoring/prometheus.yml",
            "monitoring/start-prometheus.sh",
        ):
            assert (
                archive.extractfile(f"moss-server/{name}").read()
                == (root / "docker/enterprise" / name).read_bytes()
            )


@pytest.mark.parametrize("offline", [False, True])
@pytest.mark.parametrize("damaged", [False, True])
def test_installer_requires_every_listed_image_part(installer, tmp_path, offline, damaged):
    downloads, _, run = installer
    name = f"moss-server-images-{TAG}-linux-amd64.tar.gz"
    (downloads / name).unlink()
    parts = {
        name + ".part000": b"docker image ",
        name + ".part001": b"archive",
        name + ".parts": b"2\n",
    }
    with (downloads / "SHA256SUMS.txt").open("a") as sums:
        for filename, payload in parts.items():
            (downloads / filename).write_bytes(payload)
            sums.write(f"{hashlib.sha256(payload).hexdigest()}  {filename}\n")
    if damaged:
        (downloads / (name + ".part001")).write_bytes(b"bad")
    result = run(*(["--offline"] if offline else []), no_network=offline)
    assert (result.returncode == 0) == (not damaged), result.stderr
    assert (tmp_path / "loaded.txt").exists() == (not damaged)


@pytest.mark.parametrize("machine", ["x86_64"])
@pytest.mark.parametrize("offline", [False, True])
@pytest.mark.parametrize(
    "failure", [None, "deployment", "images", "missing-checksum", "load", "unsupported-arch"]
)
def test_installer_verifies_architecture_and_payloads_before_loading(
    installer, tmp_path, machine, offline, failure
):
    downloads, _, run = installer
    archive = downloads / DEPLOY
    images = downloads / f"moss-server-images-{TAG}-linux-amd64.tar.gz"
    if failure == "deployment":
        archive.write_bytes(archive.read_bytes() + b"tampered")
    elif failure == "images":
        images.write_bytes(images.read_bytes() + b"tampered")
    elif failure == "missing-checksum":
        (downloads / "SHA256SUMS.txt").write_text(
            f"{hashlib.sha256(archive.read_bytes()).hexdigest()}  {archive.name}\n"
        )
    arguments = ["--port", "18088"]
    if offline:
        arguments += ["--offline-dir", str(downloads)]
    result = run(
        *arguments,
        machine="ppc64le" if failure == "unsupported-arch" else machine,
        fail_load=failure == "load",
        no_network=offline,
    )
    if failure:
        assert result.returncode != 0
        expected = {
            "load": "Image import failed",
            "unsupported-arch": "Only Linux amd64 is supported",
        }.get(failure, "checksum mismatch")
        assert expected in result.stderr
        assert not (tmp_path / "deployed.args").exists()
        assert not (tmp_path / "loaded.txt").exists()
    else:
        assert result.returncode == 0, result.stderr
        assert (tmp_path / "deployed.args").read_text().splitlines() == [
            "--version",
            TAG,
            "--port",
            "18088",
        ]
        loaded = Path((tmp_path / "loaded.txt").read_text())
        assert loaded.name == images.name
        if offline:
            assert loaded == images, "Read large local archives without copying them"
    if offline or failure == "unsupported-arch":
        assert not (tmp_path / "requests.jsonl").exists()
    else:
        requests = [
            json.loads(line) for line in (tmp_path / "requests.jsonl").read_text().splitlines()
        ]
        urls = [next(arg for arg in args if arg.startswith("https://")) for args in requests]
        assert len(urls) == 3
        assert {url.rsplit("/", 1)[1] for url in urls} == {
            archive.name,
            images.name,
            "SHA256SUMS.txt",
        }
        assert all(f"/releases/download/{TAG}/" in url for url in urls)


@pytest.mark.parametrize("machine", ["aarch64", "arm64", "ppc64le"])
def test_installer_rejects_non_amd64_hosts(installer, tmp_path, machine):
    _, _, run = installer
    result = run("--offline", machine=machine)
    assert result.returncode != 0
    assert "Only Linux amd64 is supported" in result.stderr
    assert not (tmp_path / "loaded.txt").exists()
    assert not (tmp_path / "deployed.args").exists()


@pytest.mark.parametrize("option", ["--offline", "--offline-dir", "--local-dir"])
def test_offline_works_without_curl_and_passes_deployment_options(installer, tmp_path, option):
    downloads, _, run = installer
    (tmp_path / "bin/curl").unlink()
    arguments = [option] if option == "--offline" else [option, str(downloads)]
    result = run(*arguments, "--install-dir", "/srv/test server", "--upgrade")
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "deployed.args").read_text().splitlines() == [
        "--version",
        TAG,
        "--install-dir",
        "/srv/test server",
        "--upgrade",
    ]


def test_offline_can_use_already_loaded_images(installer, tmp_path):
    downloads, _, run = installer
    (downloads / f"moss-server-images-{TAG}-linux-amd64.tar.gz").unlink()
    result = run("--offline")
    assert result.returncode == 0, result.stderr
    assert "already-loaded Docker images" in result.stderr
    assert not (tmp_path / "loaded.txt").exists()
    assert (tmp_path / "deployed.args").exists()


@pytest.mark.parametrize("missing", [DEPLOY, "SHA256SUMS.txt"])
def test_offline_missing_files_fail_without_downloading_or_deploying(installer, tmp_path, missing):
    downloads, _, run = installer
    (downloads / missing).unlink()
    result = run("--offline")
    assert result.returncode != 0
    assert f"Offline file is missing: {downloads / missing}" in result.stderr
    assert not (tmp_path / "loaded.txt").exists()
    assert not (tmp_path / "deployed.args").exists()


def test_offline_source_installer_infers_unique_local_version(installer, tmp_path):
    _, script, run = installer
    script.write_text(TEMPLATE.read_text())
    result = run("--offline")
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "deployed.args").read_text().splitlines() == ["--version", TAG]


def test_offline_multiple_versions_require_explicit_selection(installer, tmp_path):
    downloads, script, run = installer
    script.write_text(TEMPLATE.read_text())
    shutil.copyfile(downloads / DEPLOY, downloads / "moss-server-deploy-v2.0.0.tar.gz")
    result = run("--offline")
    assert result.returncode != 0
    assert "needs --version" in result.stderr
    assert not (tmp_path / "deployed.args").exists()
    result = run("--offline", "--version", TAG)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "arguments", [["--offline-dir"], ["--offline-dir", ""], ["--offline-dir", "absent"]]
)
def test_offline_invalid_directory_does_not_fall_back_to_network(installer, arguments):
    _, _, run = installer
    result = run(*arguments)
    assert result.returncode != 0
    assert "directory" in result.stderr.lower()


def test_shubao_offline_installer_selects_only_its_brand(installer, tmp_path):
    downloads, script, run = installer
    script.write_text(TEMPLATE.read_text().replace('asset_prefix=""', 'asset_prefix="shubao-"'))
    sums = downloads / "SHA256SUMS.txt"
    records = sums.read_text().splitlines()
    for archive in downloads.glob("*.tar.gz"):
        archive.rename(downloads / ("shubao-" + archive.name))
        archive.write_bytes(b"default installer assets")
    sums.write_text("".join(line.replace("  ", "  shubao-", 1) + "\n" for line in records))
    result = run("--offline")
    assert result.returncode == 0, result.stderr
    assert TAG in (tmp_path / "deployed.args").read_text()
