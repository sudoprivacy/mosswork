#!/usr/bin/env python3
"""Compare a storage-authority snapshot with a staged Docker workspace and sign its receipt."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path, PurePosixPath
from typing import Any

COMPONENTS = ("volume", "memory", "checkpoint")
CHALLENGE = {
    "cluster",
    "recovery_id",
    "agent_id",
    "instance_id",
    "user_id",
    "source_node",
    "source_boot",
    "source_version",
    "target_node",
    "frozen_at",
}


def require(condition: object, message: str) -> None:
    if not condition:
        raise ValueError(message)


def wire(value: Any) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def digest(value: Any) -> str:
    return hashlib.sha256(wire(value)).hexdigest()


def read_json(path: Path) -> Any:
    return json.loads(path.read_bytes())


def manifest(root: Path) -> dict[str, Any]:
    require(root.is_dir() and not root.is_symlink(), f"missing component directory: {root}")
    records: dict[str, Any] = {}
    hardlinks: dict[tuple[int, int], list[str]] = {}

    def visit(path: Path) -> None:
        rel = str(path.relative_to(root))
        before = path.lstat()
        entry: dict[str, Any] = {
            "uid": before.st_uid,
            "gid": before.st_gid,
            "mode": stat.S_IMODE(before.st_mode),
        }
        records[rel] = entry
        if stat.S_ISDIR(before.st_mode):
            entry["type"] = "directory"
            for child in sorted(path.iterdir()):
                visit(child)
        elif stat.S_ISREG(before.st_mode):
            entry["type"] = "file"
            entry["size"] = before.st_size
            with open(
                path,
                "rb",
                opener=lambda name, flags: os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK),
            ) as stream:
                opened = os.fstat(stream.fileno())
                require(
                    os.path.samestat(before, opened) and stat.S_ISREG(opened.st_mode),
                    f"file changed: {rel}",
                )
                entry["sha256"] = hashlib.file_digest(stream, "sha256").hexdigest()
            if before.st_nlink > 1:
                group = hardlinks.setdefault((before.st_dev, before.st_ino), [])
                group.append(rel)
                entry["hardlink_to"] = group[0]
                entry["nlink"] = before.st_nlink
        elif stat.S_ISLNK(before.st_mode):
            entry.update(type="symlink", target=os.readlink(path))
        else:
            raise ValueError(f"special file: {root.name}/{rel}")
        entry["xattrs"] = {
            name: hashlib.sha256(os.getxattr(path, name, follow_symlinks=False)).hexdigest()
            for name in os.listxattr(path, follow_symlinks=False)
        }
        after = path.lstat()
        require(
            os.path.samestat(before, after) and before.st_ctime_ns == after.st_ctime_ns,
            f"entry changed: {rel}",
        )

    visit(root)
    for group in hardlinks.values():
        require(len(group) == records[group[0]]["nlink"], f"hardlink outside component: {group[0]}")
    return records


def scan(root: Path) -> dict[str, Any]:
    mounts = [line.split()[4] for line in Path("/proc/self/mountinfo").read_text().splitlines()]
    result = {}
    roots = set()
    for component in COMPONENTS:
        directory = root / component
        identity = directory.lstat()
        key = (identity.st_dev, identity.st_ino)
        require(key not in roots, f"aliased component: {component}")
        roots.add(key)
        require(os.statvfs(directory).f_flag & os.ST_RDONLY, f"writable mount: {component}")
        require(
            not any(point.startswith(str(directory) + "/") for point in mounts),
            f"nested mount: {component}",
        )
        result[component] = manifest(directory)
    return result


def docker(context: str, *args: str, data: bytes | None = None) -> bytes:
    require(bool(re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*", context)), "invalid Docker context")
    return subprocess.run(
        ["docker", "--context", context, *args], input=data, stdout=subprocess.PIPE, check=True
    ).stdout


def bind(path: str, destination: str) -> str:
    require(
        PurePosixPath(path).is_absolute()
        and "," not in path
        and ".." not in PurePosixPath(path).parts,
        "invalid mount path",
    )
    return f"type=bind,source={path},destination={destination},readonly"


def mounted_scan(context: str, image: str, mounts: list[str]) -> dict[str, Any]:
    require(re.fullmatch(r"sha256:[a-f0-9]{64}", image), "pin the local reader image by ID")
    flags = [flag for mount in mounts for flag in ("--mount", mount)]
    return json.loads(
        docker(
            context,
            "run",
            "--rm",
            "-i",
            "--pull=never",
            "--network=none",
            "--read-only",
            "--user=0:0",
            "--cap-drop=ALL",
            "--cap-add=DAC_OVERRIDE",
            "--security-opt=no-new-privileges",
            *flags,
            "--entrypoint",
            "python3",
            image,
            "-IS",
            "-",
            "_scan",
            data=Path(__file__).read_bytes(),
        )
    )


def inspect_target(policy: dict, challenge: dict, node: dict, volume: str) -> dict:
    target = policy["targets"][challenge["target_node"]]
    context = target["context"]
    daemon = docker(context, "info", "--format", "{{.ID}}").decode().strip()
    require(daemon and daemon == target["daemon_id"], "target Docker daemon mismatch")
    require(
        node["node_id"] == challenge["target_node"]
        and node["role"] == "worker"
        and node["state"] == "ready"
        and node["lease_until"] > time.time(),
        "target generation unavailable",
    )
    container = node["container_id"]
    require(re.fullmatch(r"[a-f0-9]{64}", container), "invalid target container ID")
    (worker,) = json.loads(docker(context, "container", "inspect", container))
    labels = worker["Config"]["Labels"]
    nonce, started, process = node["incarnation"].rsplit(":", 2)
    require(
        worker["Id"] == container
        and worker["State"]["Running"]
        and not worker["RestartCount"]
        and labels.get("org.mosswork.node") == node["node_id"]
        and labels.get("org.mosswork.incarnation") == nonce
        and hashlib.sha256(worker["State"]["StartedAt"].encode()).hexdigest()[:16] == started
        and re.fullmatch(r"[0-9a-f]{32}", process),
        "target container generation mismatch",
    )
    (info,) = json.loads(docker(context, "volume", "inspect", volume))
    require(
        info["Name"] == volume
        and info["Driver"] == "local"
        and not info.get("Options")
        and (info.get("Labels") or {}).get("mosswork.agent.id") == challenge["agent_id"],
        "target volume identity mismatch",
    )
    require(
        not docker(context, "ps", "-q", "--filter", f"volume={volume}").strip(),
        "target volume in use",
    )
    return {
        "daemon_id": daemon,
        "container_id": container,
        "incarnation": node["incarnation"],
        "volume": info["Name"],
        "labels": info["Labels"],
        "created_at": info["CreatedAt"],
    }


def snapshot_record(document: dict, policy: dict, challenge: dict) -> dict:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    record = document["payload"]
    key = Ed25519PublicKey.from_public_bytes(
        base64.b64decode(policy["snapshot_public_key"], validate=True)
    )
    try:
        key.verify(base64.b64decode(document["signature"], validate=True), wire(record))
    except InvalidSignature as exc:
        raise ValueError("invalid snapshot catalog signature") from exc
    require(
        record["kind"] == "consistent-workspace-snapshot-v1"
        and record["consistency"] == "volume-memory-and-checkpoint",
        "snapshot consistency unavailable",
    )
    require(
        all(
            record[name] == challenge[name]
            for name in (
                "cluster",
                "agent_id",
                "instance_id",
                "user_id",
                "source_node",
                "source_boot",
                "source_version",
            )
        )
        and record["source_machine"] == policy["machines"][challenge["source_node"]],
        "snapshot source mismatch",
    )
    for name in ("snapshot_id", "checkpoint_id", "source_machine"):
        require(isinstance(record[name], str) and 0 < len(record[name]) <= 256, f"invalid {name}")
    require(
        type(record["snapshot_at"]) is int and 0 < record["snapshot_at"] <= time.time(),
        "invalid snapshot timestamp",
    )
    require(
        re.fullmatch(r"mosswork_workspace_[a-f0-9]{24}", record["volume_name"]),
        "invalid snapshot volume",
    )
    return record


def issue(args: argparse.Namespace, policy: dict, archive: dict) -> None:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    challenge = read_json(args.challenge)
    require(
        set(challenge) == CHALLENGE and challenge["cluster"] == policy["cluster"],
        "invalid recovery challenge",
    )
    for field in ("instance_id", "source_version", "user_id", "frozen_at"):
        require(
            type(challenge[field]) is int and challenge[field] >= (0 if field == "user_id" else 1),
            f"invalid {field}",
        )
    for field in CHALLENGE - {"instance_id", "source_version", "user_id", "frozen_at"}:
        require(
            isinstance(challenge[field], str) and 0 < len(challenge[field]) <= 256,
            f"invalid {field}",
        )
    require(challenge["frozen_at"] <= time.time(), "challenge is in the future")
    record = snapshot_record(read_json(args.record), policy, challenge)
    require(digest(archive) == record["manifest_sha256"], "trusted snapshot manifest mismatch")
    volume = record["volume_name"]
    target = policy["targets"][challenge["target_node"]]
    machine = policy["machines"][challenge["target_node"]]

    def current_node() -> dict:
        nodes = [row for row in read_json(args.nodes) if row["node_id"] == challenge["target_node"]]
        require(len(nodes) == 1, "target missing from Control inventory")
        return nodes[0]

    node = current_node()
    observation = inspect_target(policy, challenge, node, volume)
    staging = target["instances"][str(challenge["instance_id"])]
    roots = [PurePosixPath(staging[name]) for name in ("memory", "checkpoint")]
    require(
        not roots[0].is_relative_to(roots[1]) and not roots[1].is_relative_to(roots[0]),
        "overlapping staging roots",
    )
    mounts = [f"type=volume,source={volume},destination=/trees/volume,readonly,volume-nocopy"]
    mounts.extend(bind(staging[name], f"/trees/{name}") for name in ("memory", "checkpoint"))
    restored = mounted_scan(target["context"], policy["reader_image"], mounts)
    for component in COMPONENTS:
        for path in sorted(archive[component].keys() | restored[component].keys()):
            require(
                archive[component].get(path) == restored[component].get(path),
                f"restore mismatch: {component}/{path}",
            )
    require(
        inspect_target(policy, challenge, current_node(), volume) == observation,
        "target changed during comparison",
    )
    context = {
        "snapshot_record": record,
        "challenge": challenge,
        "target_machine": machine,
        "target": observation,
        "staging": staging,
    }
    archive_digest = digest({**context, "manifest_sha256": digest(archive)})
    restored_digest = digest({**context, "manifest_sha256": digest(restored)})
    payload = {
        "kind": "restored-snapshot-v1",
        "challenge": challenge,
        "target_machine": machine,
        "target_boot": node["incarnation"],
        "volume_name": volume,
        "volume_agent_label": observation["labels"]["mosswork.agent.id"],
        "snapshot_id": record["snapshot_id"],
        "checkpoint_id": record["checkpoint_id"],
        "snapshot_at": record["snapshot_at"],
        "verified_at": int(time.time()),
        "archive_manifest_sha256": archive_digest,
        "restored_manifest_sha256": restored_digest,
        "consistency": record["consistency"],
    }
    key = serialization.load_pem_private_key(args.key.read_bytes(), password=None)
    require(isinstance(key, Ed25519PrivateKey), "expected Ed25519 recovery key")
    certificate = {
        "payload": payload,
        "signature": base64.b64encode(key.sign(wire(payload))).decode(),
    }
    require(not os.path.lexists(args.output), "output directory already exists")
    with tempfile.TemporaryDirectory(dir=args.output.parent) as temporary:
        staging_dir = Path(temporary)
        (staging_dir / "evidence.json").write_bytes(
            wire({**context, "manifest_sha256": digest(archive)})
        )
        (staging_dir / "certificate.json").write_bytes(wire(certificate))
        staging_dir.rename(args.output)


def main() -> None:
    if sys.argv[1:] == ["_scan"]:
        sys.stdout.buffer.write(wire(scan(Path("/trees"))))
        return
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("manifest", "issue"):
        sub = commands.add_parser(command)
        sub.add_argument("--policy", type=Path, required=True)
        sub.add_argument("--snapshot", required=True)
        if command == "issue":
            for name in ("record", "challenge", "nodes", "key", "output"):
                sub.add_argument(f"--{name}", type=Path, required=True)
    args = parser.parse_args()
    policy = read_json(args.policy)
    archive = mounted_scan(
        policy["snapshot_context"], policy["reader_image"], [bind(args.snapshot, "/trees")]
    )
    if args.command == "manifest":
        print(digest(archive))
    else:
        issue(args, policy, archive)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, OSError, subprocess.SubprocessError) as exc:
        sys.exit(str(exc))
