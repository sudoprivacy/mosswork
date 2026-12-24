"""Offline lifecycle metadata checks, using the Python in the installed app image."""

import hashlib
import json
import re
import sys
import tarfile
from pathlib import Path

CONTROL_ROLES = ("pg", "communication", "control", "web", "edge")
WORKER_BUILD = r"(?:\+worker\.[0-9a-f]{7,64})?"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def ordered_roles(record, settings):
    roles = json.loads(record.read_bytes())
    workers = next(
        line[8:] for line in settings.read_text().splitlines() if line.startswith("WORKERS=")
    )
    nodes = [item["id"] for item in json.loads(workers.strip().strip("'"))]
    require(
        isinstance(roles, list)
        and roles
        and len(roles) == len(set(roles))
        and all(
            isinstance(name, str) and re.fullmatch("[a-z][a-z0-9-]{0,47}", name) for name in roles
        )
        and set(roles) <= set(CONTROL_ROLES) | set(nodes)
        and not set(nodes) & {*CONTROL_ROLES, "im-migrate", "initialize"},
        "Invalid installed.json or missing original worker definition",
    )
    return [role for role in (*CONTROL_ROLES, *nodes) if role in roles]


def version_key(version):
    match = re.fullmatch(
        r"v(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
        r"(?:-([a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)*))?" + WORKER_BUILD,
        version,
    )
    require(match, f"Cannot compare release version {version!r}")
    prerelease = match[4]
    identifiers = [
        (0, int(part)) if part.isdigit() else (1, part) for part in (prerelease or "").split(".")
    ]
    return tuple(map(int, match.groups()[:3])), prerelease is None, identifiers


def unpack(archive, stage):
    root = None
    with tarfile.open(archive, mode="r|gz") as stream:
        for member in stream:
            path = Path(member.name)
            require(
                path.parts
                and not path.is_absolute()
                and ".." not in path.parts
                and (member.isfile() or member.isdir()),
                f"Unexpected archive entry {member.name!r}",
            )
            if root is None:
                root = path.parts[0]
                require(
                    re.fullmatch(rf"moss-server-v[0-9A-Za-z._-]+{WORKER_BUILD}-linux-amd64", root),
                    "Invalid bundle root",
                )
            require(root == path.parts[0], "Expected one bundle root")
            stream.extract(member, stage, filter="data")
    require(root, "Empty release archive")
    return root


def verify_bundle(root, installed, *, hashes_checked=False):
    version = (root / "VERSION").read_text().strip()
    require(
        version_key(version) >= version_key(installed),
        "Downgrade requires restoring the matching database, volumes and release backup",
    )
    manifest = json.loads((root / "manifest.json").read_bytes())
    require(
        manifest["version"] == version and manifest["platform"] == "linux/amd64",
        "Release manifest mismatch",
    )
    images = {}
    for line in (root / "images.tsv").read_text().splitlines():
        kind, ref, ident = line.split()
        require(
            kind not in images and re.fullmatch(r"sha256:[a-f0-9]{64}", ident),
            "Invalid image entry",
        )
        images[kind] = {"ref": ref, "id": ident}
    require(
        set(images) == {"app", "im", "pg", "edge"} and images == manifest["images"],
        "Image manifest mismatch",
    )
    checksums = {}
    for line in (root / "SHA256SUMS").read_text().splitlines():
        match = re.fullmatch(r"([a-f0-9]{64}) [ *]\./(.+)", line)
        require(match, "Invalid SHA256SUMS entry")
        name = match[2]
        require(name not in checksums, "Duplicate SHA256SUMS entry")
        checksums[name] = match[1]

    required = {
        "VERSION",
        "deploy.sh",
        "init.sh",
        "manifest.json",
        "images.tsv",
        "compose/manage.py",
        "compose/initialize.py",
        "compose/render.py",
        "config/site.env.example",
        "compose/local_config.py",
        "compose/worker_join.py",
        "config/site.env.template",
        "usage.sh",
        "verify.sh",
        "local_start.sh",
        "start.sh",
    }
    required.update(f"images/{kind}.tar.gz" for kind in images)
    require(required <= checksums.keys(), "Incomplete release checksum manifest")
    files = set()
    for path in root.rglob("*"):
        require(not path.is_symlink(), f"Unexpected bundle symlink {path}")
        if path.is_dir():
            continue
        require(path.is_file(), f"Unexpected bundle entry {path}")
        name = path.relative_to(root).as_posix()
        if name not in {"SHA256SUMS", "config/site.env"}:
            files.add(name)
    # Operators may add site.env when unpacking a delivery. Only installed settings are used.
    if "config/site.env" in checksums:
        files.add("config/site.env")
    require(files == checksums.keys(), "Release file set differs from SHA256SUMS")
    # Older im-ready helpers did not mount or read a migration index.
    index = "compose/im-migrations.json"
    if (
        "im_migrations" in manifest
        or index in files
        or any(
            b"im-migrations.json" in (root / helper).read_bytes()
            for helper in ("compose/initialize.py", "compose/render.py")
        )
    ):
        require(manifest.get("im_migrations") == index, "Missing or invalid im_migrations entry")
        require(index in files, f"Incomplete release checksum manifest: {index}")
    if not hashes_checked:
        for name in sorted(files):
            with (root / name).open("rb") as source:
                require(
                    hashlib.file_digest(source, "sha256").hexdigest() == checksums[name],
                    f"Release checksum mismatch: {name}",
                )
    return version


if __name__ == "__main__":
    operation, *args = sys.argv[1:]
    if operation == "roles":
        print(*ordered_roles(Path(args[0]), Path(args[1])), sep="\n")
    elif operation == "unpack":
        print(unpack(Path(args[0]), Path(args[1])))
    elif operation in ("verify", "verify-index"):
        print(verify_bundle(Path(args[0]), args[1], hashes_checked=operation == "verify-index"))
    else:
        raise SystemExit("Unknown lifecycle operation")
