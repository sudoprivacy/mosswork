"""Assemble the standalone offline Web/Control/Worker deployment files."""

from __future__ import annotations

import argparse
import hashlib
import io
import tarfile
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "docker" / "enterprise"
FILES = (
    "ARCHITECTURE.md",
    "Dockerfile.multihost-offline",
    "MULTIHOST.md",
    "WORKER-ALERTS.md",
    "build-multihost-images.sh",
    "compose.control-host.yml",
    "compose.worker-host.yml",
    "init-databases.sh",
    "multihost-nginx.conf.example",
    "multihost-control.env.example",
    "multihost-worker.env.example",
    "multihost.py",
    "prepare.sh",
    "verify_image_timezone.py",
    "verify_workspace_restore.py",
)


def package(destination: Path) -> None:
    files = {name: (SOURCE / name).read_bytes() for name in FILES}
    guide = "docs/design/workspace-recovery-certificates.md"
    files[guide] = (SOURCE.parents[1] / guide).read_bytes()
    files["SHA256SUMS"] = "".join(
        f"{hashlib.sha256(data).hexdigest()}  {name}\n" for name, data in files.items()
    ).encode()
    with destination.open("xb") as output:
        try:
            with tarfile.open(fileobj=output, mode="w:gz") as archive:
                for name, data in files.items():
                    member = tarfile.TarInfo(f"moss-server-multihost/{name}")
                    member.size = len(data)
                    member.mode = 0o755 if name.endswith(".sh") else 0o644
                    archive.addfile(member, io.BytesIO(data))
        except BaseException:
            destination.unlink()
            raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    package(parser.parse_args().output)
