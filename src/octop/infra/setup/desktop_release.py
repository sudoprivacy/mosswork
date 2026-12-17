"""Resolve enterprise desktop installer files supplied by a server deployment."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import zipfile
from collections.abc import Buffer, Iterator
from functools import lru_cache
from pathlib import Path
from typing import Any

from octop.branding import build_brand
from octop.config import MossworkConfig
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.setup.desktop_update import STABLE, artifact_path, validate_manifest
from octop.infra.setup.installer_brand import verify_installer

INSTALLER_FILENAMES = {
    "windows": "mosswork-company-windows-amd64-{version}.exe",
    "macos": "mosswork-company-macos-arm64-{version}.dmg",
}


def installer_path(config: MossworkConfig, home: Path, version: str, platform: str) -> Path:
    """Locate one published installer from the server's version-matched pair."""
    path = _release_file(config, home, INSTALLER_FILENAMES[platform].format(version=version))
    try:
        verify_installer(path, version, build_brand())
    except ValueError as exc:
        raise MossworkError.localized(ErrorCode.DESKTOP_UPDATE_MANIFEST_INVALID) from exc
    return path


def _release_file(config: MossworkConfig, home: Path, filename: str) -> Path:
    source = home / Path(config.enterprise_release_source).expanduser()
    path = source / filename
    if path.is_symlink() or not path.is_file():
        raise MossworkError.localized(ErrorCode.NOT_FOUND)
    return path


def update_payload(config: MossworkConfig, home: Path, version: str, filename: str) -> Path:
    artifact_path(version, filename)
    return _release_file(config, home, filename)


def update_manifest(config: MossworkConfig, home: Path, version: str) -> dict[str, Any]:
    if not re.fullmatch(STABLE, version):
        raise MossworkError.localized(ErrorCode.DESKTOP_UPDATE_NOT_PUBLISHED)
    source = home / Path(config.enterprise_release_source).expanduser()
    if all(
        (source / name.format(version=version)).is_file() for name in INSTALLER_FILENAMES.values()
    ):
        artifacts = []
        for platform, arch in (("windows", "amd64"), ("macos", "arm64")):
            installer = installer_path(config, home, version, platform)
            stat = installer.stat()
            size, digest = _zip_digest(
                installer, config.company_url or "", stat.st_mtime_ns, stat.st_size, stat.st_ino
            )
            filename = installer.stem + ".zip"
            artifacts.append(
                {
                    "platform": "darwin" if platform == "macos" else "windows",
                    "arch": arch,
                    "filename": filename,
                    "size": size,
                    "digestAlgo": "sha256",
                    "digest": digest,
                    "url": f"../releases/v{version}/{filename}",
                }
            )
        return {
            "schemaVersion": 1,
            "channel": "stable",
            "version": version,
            "metadata": {
                "distribution": "mosswork-company",
                "package": "enterprise-zip",
                "brand": build_brand(),
            },
            "artifacts": artifacts,
        }
    try:
        path = _release_file(config, home, f"desktop-update-{version}.json")
        with path.open("rb") as manifest_file:
            raw = manifest_file.read(64 * 1024 + 1)
    except (MossworkError, FileNotFoundError) as exc:
        raise MossworkError.localized(ErrorCode.DESKTOP_UPDATE_NOT_PUBLISHED) from exc
    if len(raw) > 64 * 1024:
        raise ValueError("Native update manifest exceeds its size limit")
    manifest = validate_manifest(json.loads(raw))
    if manifest["version"] != version:
        raise ValueError("Native update manifest does not match the server version")
    for artifact in manifest["artifacts"]:
        expected = "../" + artifact_path(version, artifact["filename"])
        if artifact["url"] != expected:
            raise ValueError("Native update artifact leaves the local release directory")
        try:
            path = update_payload(config, home, version, artifact["filename"])
            size = path.stat().st_size
            if not 0 < size <= 2 << 30 or size != artifact["size"]:
                raise ValueError("Native update artifact size does not match the manifest")
        except (MossworkError, FileNotFoundError) as exc:
            raise ValueError("Native update artifact is missing") from exc
    return manifest


class _ZipOutput(io.RawIOBase):
    """Non-seekable ZIP output, drained after each installer chunk."""

    def __init__(self) -> None:
        self.pending = bytearray()

    def write(self, data: Buffer, /) -> int:
        view = memoryview(data)
        self.pending.extend(view)
        return view.nbytes

    def drain(self) -> bytes:
        data = bytes(self.pending)
        self.pending.clear()
        return data


def installer_download_name(origin: str, extension: str) -> str:
    origin = origin.rstrip("/")
    if not origin:
        return f"mosswork-default{extension}"
    encoded = base64.urlsafe_b64encode(origin.encode("utf-8")).decode("ascii").rstrip("=")
    name = f"mosswork-{encoded}.company{extension}"
    # Leave room for the copy suffix Finder and browsers add on repeated downloads.
    if len(name) > 245:
        raise ValueError("MOSSWORK_COMPANY_URL exceeds the 168-byte installer address limit")
    return name


def configured_installer(path: Path, origin: str) -> Iterator[bytes]:
    """Stream the original native installer and per-user provisioning files."""
    output = _ZipOutput()
    with path.open("rb") as source, zipfile.ZipFile(output, "w") as archive:
        archive.writestr(zipfile.ZipInfo("mosswork-install/payload/server-url.txt"), origin + "\n")
        native = zipfile.ZipInfo(f"mosswork-install/payload/mosswork{path.suffix}")
        native.file_size = os.fstat(source.fileno()).st_size
        with archive.open(native, "w") as payload:
            yield output.drain()
            while chunk := source.read(1024 * 1024):
                payload.write(chunk)
                yield output.drain()
    yield output.drain()


@lru_cache(maxsize=12)
def _zip_digest(
    path: Path, origin: str, mtime_ns: int, file_size: int, inode: int
) -> tuple[int, str]:
    """Reuse the digest until the installed file or deployment address changes."""
    digest = hashlib.sha256()
    size = 0
    for chunk in configured_installer(path, origin):
        digest.update(chunk)
        size += len(chunk)
    return size, base64.b64encode(digest.digest()).decode("ascii")
