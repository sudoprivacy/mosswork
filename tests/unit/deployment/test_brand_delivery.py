"""Distribution bytes, historical default compatibility and branded delivery scripts."""

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from octop import __version__
from octop.branding import build_brand
from octop.config import MossworkConfig
from octop.infra.errors import MossworkError
from octop.infra.setup import desktop_release, desktop_update

ROOT = Path(__file__).resolve().parents[3]
VERSION = "1.2.3"


def make_installer(directory: Path, platform: str, brand: str, version: str = VERSION) -> Path:
    path = directory / desktop_release.INSTALLER_FILENAMES[platform].format(version=version)
    data = (platform + brand).encode()
    path.write_bytes(data)
    record = {
        "brand": brand,
        "version": version,
        "installer": path.name,
        "sha256": hashlib.sha256(data).hexdigest(),
    }
    path.with_name(path.name + ".brand.json").write_text(json.dumps(record))
    return path


def test_offline_image_client_delivery_script(tmp_path):
    workflow = yaml.safe_load((ROOT / ".github/workflows/mosswork-release.yml").read_bytes())
    steps = workflow["jobs"]["bundle"]["steps"]
    name = "Check local client delivery in the offline image"
    command = next(step["run"] for step in steps if step.get("name") == name)
    script = command.split("<<'PY'\n", 1)[1].split("\nPY", 1)[0]
    script = script.replace('Path("/data/.mosswork")', "Path.cwd()")
    brand = build_brand()
    for platform in ("macos", "windows"):
        make_installer(tmp_path, platform, brand, __version__)
    subprocess.run(
        [sys.executable, "-B", "-c", script],
        cwd=tmp_path,
        env={
            **os.environ,
            "RELEASE_VERSION": __version__,
            "PRERELEASE": "false",
            "MOSSWORK_BUILD_BRAND": brand,
            "MOSSWORK_ENTERPRISE_RELEASE_SOURCE": str(tmp_path),
            "MOSSWORK_DESKTOP_UPDATE_SOURCE": "local",
            "MOSSWORK_COMPANY_URL": "https://offline.example.test",
        },
        check=True,
        timeout=30,
    )


@pytest.mark.parametrize("brand", ["mosswork", "shubao"])
@pytest.mark.parametrize("issue", ["none", "mixed", "tampered", "unmarked"])
def test_installer_and_update_manifest_use_packaged_brand(tmp_path, monkeypatch, brand, issue):
    config = MossworkConfig(enterprise_release_source=str(tmp_path))
    monkeypatch.setattr(desktop_release, "build_brand", lambda: brand)
    monkeypatch.setattr(desktop_update, "build_brand", lambda: brand)
    other = "shubao" if brand == "mosswork" else "mosswork"
    for platform in ("windows", "macos"):
        file = make_installer(tmp_path, platform, other if issue == "mixed" else brand)
        if issue == "unmarked":
            file.with_name(file.name + ".brand.json").unlink()
        elif issue == "tampered":
            file.write_bytes(b"another installer")
    if issue == "none" or (issue == "unmarked" and brand == "mosswork"):
        manifest = desktop_release.update_manifest(config, tmp_path, VERSION)
        assert manifest["metadata"]["brand"] == brand
        assert {a["platform"] for a in manifest["artifacts"]} == {"darwin", "windows"}
        monkeypatch.setattr(desktop_update, "build_brand", lambda: other)
        with pytest.raises(ValueError):
            desktop_update.validate_manifest(manifest)
    else:
        with pytest.raises(MossworkError):
            desktop_release.update_manifest(config, tmp_path, VERSION)


@pytest.mark.skipif(os.name != "posix", reason="Release scripts require Bash")
def test_packaging_refuses_mixed_installers(tmp_path):
    make_installer(tmp_path, "macos", "shubao")
    make_installer(tmp_path, "windows", "mosswork")
    result = subprocess.run(
        ["bash", ROOT / "tools/package_deploy_clients.sh", "v" + VERSION, tmp_path, tmp_path],
        env={**os.environ, "MOSSWORK_BUILD_BRAND": "shubao"},
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0 and "mismatch" in result.stderr
    assert not list(tmp_path.glob("*.tar.gz"))


@pytest.mark.skipif(os.name != "posix", reason="Release scripts require Bash")
@pytest.mark.parametrize("split", [False, True])
def test_branded_release_fetches_matching_archive(tmp_path, split):
    directory = tmp_path / "release"
    directory.mkdir()
    name = f"moss-server-v{VERSION}-linux-amd64.tar.gz"
    contents = b"brand specific image"
    (directory / (name + ".sha256")).write_text(f"{hashlib.sha256(contents).hexdigest()}  {name}\n")
    if split:
        part = name + ".part000"
        (directory / (name + ".parts.sha256")).write_text(
            f"{hashlib.sha256(contents).hexdigest()}  {part}\n"
        )
        (directory / part).write_bytes(contents)
    else:
        (directory / name).write_bytes(contents)
    (directory / "fetch-bundle.sh").write_bytes((ROOT / "tools/fetch-bundle.sh").read_bytes())
    subprocess.run(
        [
            sys.executable,
            ROOT / "tools/release_brands.py",
            "--brand",
            "shubao",
            "--namespace",
            directory,
        ],
        check=True,
    )
    # Both brands can coexist in the same release directory.
    (directory / name).write_bytes(b"default")
    output = tmp_path / "download"
    subprocess.run(
        [
            "bash",
            directory / "shubao-fetch-bundle.sh",
            "--tag",
            "v" + VERSION,
            "--from-dir",
            directory,
            "--output",
            output,
        ],
        check=True,
    )
    assert (output / name).read_bytes() == contents


def test_an_invalid_download_does_not_interrupt_voucher_claims(tmp_path, monkeypatch):
    from octop.api.routers import auth

    monkeypatch.setattr(auth, "__version__", VERSION)
    monkeypatch.setattr(desktop_release, "build_brand", lambda: "mosswork")
    config = MossworkConfig(enterprise_release_source=str(tmp_path))
    make_installer(tmp_path, "windows", "shubao")
    server = SimpleNamespace(
        paths=SimpleNamespace(root=tmp_path), services=SimpleNamespace(config=config)
    )
    assert auth.matching_client_downloads(server) is None
