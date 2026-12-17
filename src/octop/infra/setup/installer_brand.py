"""Check the native installer bytes against the record produced during packaging."""

from __future__ import annotations

import argparse
import hashlib
import json
from functools import lru_cache
from pathlib import Path


@lru_cache(maxsize=16)
def _digest(path: Path, ctime_ns: int, mtime_ns: int, size: int, inode: int) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify_installer(path: Path, version: str, brand: str) -> None:
    record = path.with_name(path.name + ".brand.json")
    if path.is_symlink() or not path.is_file() or record.is_symlink():
        raise ValueError(f"Invalid installer or brand record: {path.name}")
    if not record.exists() and brand == "mosswork":
        return  # Historical default installers predate brand records.
    if not record.is_file():
        raise ValueError(f"Missing brand record: {record.name}")
    metadata = json.loads(record.read_bytes())
    stat = path.stat()
    expected = {
        "brand": brand,
        "version": version,
        "installer": path.name,
        "sha256": _digest(path, stat.st_ctime_ns, stat.st_mtime_ns, stat.st_size, stat.st_ino),
    }
    if metadata != expected:
        raise ValueError(f"Installer brand, version or SHA-256 mismatch: {path.name}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("brand", choices=("mosswork", "shubao"))
    parser.add_argument("version")
    parser.add_argument("installer", type=Path)
    args = parser.parse_args()
    verify_installer(args.installer, args.version, args.brand)
