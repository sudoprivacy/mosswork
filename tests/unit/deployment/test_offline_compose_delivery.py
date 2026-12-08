"""Exercise the release shell steps with local archives and a loopback release server."""

import functools
import hashlib
import http.server
import io
import json
import os
import shutil
import subprocess
import tarfile
import threading
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Release scripts require Bash")
ROOT = Path(__file__).resolve().parents[3]
TAG = "v1.2.3"
NAME = f"moss-server-{TAG}-linux-amd64.tar.gz"
FETCH = ROOT / "tools/fetch-bundle.sh"
JOBS = yaml.safe_load((ROOT / ".github/workflows/mosswork-release.yml").read_bytes())["jobs"]


def run(args, cwd, **env):
    return subprocess.run(
        args, cwd=cwd, env={**os.environ, **env}, text=True, capture_output=True, timeout=30
    )


def success(result):
    assert result.returncode == 0, result.stdout + result.stderr


def step(job, name):
    return next(s for s in JOBS[job]["steps"] if s.get("name") == name)


def write_sum(directory, filename, data):
    digest = hashlib.sha256(data).hexdigest()
    (directory / f"{filename}.sha256").write_text(f"{digest}  {filename}\n")


def docker_save(path, ref, arch="amd64", *, oci=True):
    config = json.dumps({"os": "linux", "architecture": arch}).encode()
    ident = hashlib.sha256(config).hexdigest()
    config_name = f"blobs/sha256/{ident}" if oci else f"{ident}.json"
    layer = "layer/layer.tar"
    manifest = [{"Config": config_name, "RepoTags": [ref], "Layers": [layer]}]
    with tarfile.open(path, "w:gz") as archive:
        for name, data in [
            (layer, b"layer data"),
            (config_name, config),
            ("manifest.json", json.dumps(manifest).encode()),
        ]:
            info = tarfile.TarInfo(name if oci else "./" + name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return "sha256:" + ident


@pytest.mark.parametrize("fault", ["", "tag", "arch", "crc", "missing", "duplicate"])
def test_package_contents_identity_and_failure_cleanup(tmp_path, fault):
    cache = tmp_path / "docker saves"
    cache.mkdir()
    out = tmp_path / "candidate"
    out.mkdir()
    # A failed candidate refresh must preserve both files from the last success.
    (out / NAME).write_bytes(b"old")
    write_sum(out, NAME, b"old")
    rows = []
    for role in ("app", "im", "pg", "edge"):
        ref = f"moss-offline/{role}:example"
        image = cache / f"{role}.tar.gz"
        arch = "arm64" if fault == "arch" and role == "pg" else "amd64"
        ident = docker_save(image, ref, arch, oci=role != "app")
        if fault == "tag" and role == "im":
            ref += "-wrong"
        rows.append(f"{role} {ref} {ident}\n")
    image = cache / "edge.tar.gz"
    if fault == "crc":
        image.write_bytes(image.read_bytes()[:-6])
    if fault == "missing":
        image.unlink()
    if fault == "duplicate":
        rows.append(rows[0])
    (cache / "images.tsv").write_text("".join(rows))
    result = run(
        ["bash", ROOT / "tools/package_offline_compose.sh", TAG, "a" * 40, "b" * 64, cache, out],
        tmp_path,
    )
    assert not list(out.glob(".pack.*"))
    if fault:
        assert result.returncode != 0
        assert (out / NAME).read_bytes() == b"old"
    else:
        success(result)
        with tarfile.open(out / NAME) as archive:
            archive.extractall(out, filter="data")
        bundle = out / NAME.removesuffix(".tar.gz")
        success(run(["sha256sum", "-c", "SHA256SUMS"], bundle))
        for handbook in ("README-运维.md", "架构说明.md"):
            source = ROOT / "docker/enterprise/offline" / handbook
            assert (bundle / handbook).read_bytes() == source.read_bytes()
        manifest = json.loads((bundle / "manifest.json").read_bytes())
        assert (manifest["revision"], manifest["source_sha256"]) == ("a" * 40, "b" * 64)
        assert set(manifest["images"]) == {"app", "im", "pg", "edge"}
        assert (bundle / "images/app.tar.gz").read_bytes() == (cache / "app.tar.gz").read_bytes()
        assert (bundle / "deploy.sh").stat().st_mode & 0o111
    success(run(["sha256sum", "-c", NAME + ".sha256"], out))


@pytest.fixture
def release(tmp_path):
    assets = tmp_path / "release files"
    assets.mkdir()
    requests = []
    errors = {}

    class Handler(http.server.SimpleHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path.lstrip("/"))
            if self.path in errors:
                self.send_error(errors[self.path])
            else:
                super().do_GET()

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), functools.partial(Handler, directory=str(assets))
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    output = tmp_path / "delivery"
    output.mkdir()

    base_url = f"http://127.0.0.1:{server.server_port}"

    def fetch(**env):
        return run(
            ["bash", FETCH, "--tag", TAG, "--output", output],
            tmp_path,
            MOSSWORK_RELEASE_BASE=base_url,
            NO_PROXY="127.0.0.1",
            **env,
        )

    try:
        yield assets, output, fetch, requests, errors, base_url
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def prepare(assets, payload, limit):
    (assets / NAME).write_bytes(payload)
    write_sum(assets, NAME, payload)
    shutil.copy(FETCH, assets)
    config = step("publish", "Prepare offline GitHub assets")
    assert config["env"] == {"ASSET_LIMIT_BYTES": str(2**31), "PART_BYTES": str(2**30)}
    success(
        run(
            ["bash", "-c", config["run"]],
            assets,
            RELEASE_TAG=TAG,
            ASSET_LIMIT_BYTES=str(limit),
            PART_BYTES=str(limit // 2),
        )
    )


@pytest.mark.parametrize("size", [99, 100, 101])
def test_release_threshold_fetch_and_cos_reassembly(release, tmp_path, size):
    assets, output, fetch, *_ = release
    data = bytes(range(size))
    prepare(assets, data, 100)
    assert (assets / NAME).exists() == (size < 100)
    success(fetch())
    assert (output / NAME).read_bytes() == data
    sums = "".join(
        f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.name}\n" for p in assets.iterdir()
    )
    (assets / "SHA256SUMS.txt").write_text(sums)
    (tmp_path / "tools").mkdir()
    shutil.copy(FETCH, tmp_path / "tools")
    shell = step("cos", "Reassemble the complete archive from the published GitHub assets")["run"]
    success(run(["bash", "-c", shell], assets, RELEASE_TAG=TAG))
    assert (assets / NAME).read_bytes() == data
    success(run(["sha256sum", "-c", "SHA256SUMS.txt"], assets))


def test_missing_corrupt_and_resumed_parts(release):
    assets, output, fetch, requests, *_ = release
    data = bytes(range(123))
    prepare(assets, data, 100)
    first, second, third = sorted(assets.glob("*.part[0-9][0-9][0-9]"))
    correct = second.read_bytes()
    second.unlink()
    assert fetch().returncode != 0
    assert not (output / NAME).exists()
    assert (output / first.name).read_bytes() == first.read_bytes()
    second.write_bytes(b"corrupt")
    assert fetch().returncode != 0
    assert not (output / second.name).exists()
    second.write_bytes(correct)
    requests.clear()
    success(fetch())
    assert requests == [NAME + ".sha256", NAME + ".parts.sha256", second.name, third.name]
    assert not list(output.glob(".fetch.*"))
    requests.clear()
    success(fetch())
    assert requests == [NAME + ".sha256"]


@pytest.mark.parametrize(
    "fault",
    ["empty", "unordered", "gap", "extra", "wrong-name", "wrong-whole", "http", "single-corrupt"],
)
def test_failure_preserves_previous_delivery(release, fault):
    assets, output, fetch, requests, errors, _ = release
    data = bytes(range(123))
    prepare(assets, data, 200 if fault == "single-corrupt" else 100)
    index = assets / (NAME + ".parts.sha256")
    if fault in {"empty", "unordered", "gap", "extra"}:
        lines = index.read_text().splitlines()
        modified = {
            "empty": [],
            "unordered": lines[::-1],
            "gap": lines[1:],
            "extra": [lines[0] + " tail"],
        }
        index.write_text("\n".join(modified[fault]))
    elif fault == "wrong-name":
        (assets / (NAME + ".sha256")).write_text("a" * 64 + "  unrelated-file\n")
    elif fault == "wrong-whole":
        write_sum(assets, NAME, b"incorrect source")
    elif fault == "http":
        errors["/" + index.name] = 403
    else:
        (assets / NAME).write_bytes(b"truncated")
    (output / NAME).write_bytes(b"previous delivery")
    (output / (NAME + ".sha256")).write_text("previous checksum")
    assert fetch().returncode != 0
    assert (output / NAME).read_bytes() == b"previous delivery"
    assert (output / (NAME + ".sha256")).read_text() == "previous checksum"
    assert not list(output.glob(".fetch.*"))
    if fault == "http":
        assert NAME not in requests


def test_reassembly_space_before_writing_output(tmp_path):
    assets = tmp_path / "assets"
    assets.mkdir()
    prepare(assets, b"x" * 2048, 2048)
    low_space = tmp_path / "df"
    low_space.write_text("#!/bin/sh\necho 'disk 1024 1023 1 99% /'\n")
    low_space.chmod(0o755)
    result = run(
        ["bash", FETCH, "--tag", TAG, "--from-dir", assets, "--output", tmp_path],
        tmp_path,
        PATH=str(tmp_path) + os.pathsep + os.environ["PATH"],
    )
    assert result.returncode != 0
    assert "need 2048 bytes, available 1024" in result.stderr
    assert not (tmp_path / NAME).exists()
    assert not list(tmp_path.glob(".fetch.*"))


@pytest.mark.parametrize("fault", ["", "wrong-bytes", "wrong-sidecar"])
def test_cos_verification_before_stable_promotion(release, tmp_path, fault):
    objects, _, _, _, _, base_url = release
    served = objects / "mosswork/release/releases" / TAG
    served.mkdir(parents=True)
    local = tmp_path / "release"
    local.mkdir()
    payload = b"verified whole archive"
    write_sum(local, NAME, payload)
    (served / NAME).write_bytes(payload[::-1] if fault == "wrong-bytes" else payload)
    write_sum(served, NAME, b"other" if fault == "wrong-sidecar" else payload)
    summary = tmp_path / "summary"
    verify = step("cos", "Verify the complete COS download")
    promote = step("cos", "Promote the verified stable release")
    steps = JOBS["cos"]["steps"]
    assert steps.index(verify) < steps.index(promote)
    assert promote["if"] == "${{ needs.source.outputs.prerelease == 'false' }}"
    result = run(
        ["bash", "-c", verify["run"]],
        tmp_path,
        RELEASE_TAG=TAG,
        COS_ROOT_PATH="mosswork/release",
        COS_PUBLIC_BASE_URL=base_url,
        GITHUB_STEP_SUMMARY=str(summary),
        NO_PROXY="127.0.0.1",
    )
    if fault:
        assert result.returncode != 0
        assert not summary.exists()
    else:
        success(result)
        assert NAME + ".sha256" in summary.read_text()
