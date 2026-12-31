"""Prepare node credentials and operate one multi-host Compose project locally."""

from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import os
import re
import secrets
import shutil
import ssl
import stat
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent
SOCKET = Path("/var/run/docker.sock")
DOCKER = ["docker", "--host", f"unix://{SOCKET}"]
NODE_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
MEMORY = re.compile(r"([1-9][0-9]*)\s*([bkmg]?)", re.IGNORECASE)


def credentials(directory: Path, nodes: list[str]) -> None:
    if (
        not 1 <= len(nodes) <= 16
        or len(set(nodes)) != len(nodes)
        or not all(NODE_ID.fullmatch(node) for node in nodes)
    ):
        raise ValueError(
            "Use 1–16 distinct node IDs containing letters, digits, underscores or hyphens"
        )
    directory.mkdir(mode=0o700)
    try:
        private = directory / "runtime-grant-private.pem"
        public = directory / "runtime-grant-public.pem"
        subprocess.run(["openssl", "genpkey", "-algorithm", "ED25519", "-out", private], check=True)
        subprocess.run(["openssl", "pkey", "-in", private, "-pubout", "-out", public], check=True)
        registry = {}
        for node in nodes:
            token = secrets.token_urlsafe(32)
            (directory / f"{node}.token").write_text(token + "\n", encoding="ascii")
            registry[node] = hashlib.sha256(token.encode("ascii")).hexdigest()
        (directory / "node-registry.json").write_text(
            json.dumps(registry, indent=2) + "\n", encoding="ascii"
        )
    except BaseException:
        shutil.rmtree(directory)
        raise


def origin(value: str, *, tls: bool = False) -> str:
    parsed = urlsplit(value)
    if (
        parsed.scheme not in ({"https"} if tls else {"http", "https"})
        or not parsed.hostname
        or parsed.username is not None
        or parsed.query
        or parsed.fragment
        or parsed.path not in {"", "/"}
    ):
        raise ValueError("Expected a fixed HTTPS Control origin or HTTP(S) worker origin")
    if parsed.hostname == "localhost" or parsed.port == 0:
        raise ValueError("Use an address reachable from peer containers")
    try:
        address = ipaddress.ip_address(parsed.hostname)
    except ValueError:
        return value.rstrip("/")
    if address.is_loopback or address.is_unspecified:
        raise ValueError("Use an address reachable from peer containers")
    return value.rstrip("/")


def compose(role: str, env_file: Path) -> list[str]:
    if not env_file.is_file() or env_file.stat().st_mode & 0o077:
        raise ValueError("A private deployment env file (0600) is required")
    return [
        *DOCKER,
        "compose",
        "--env-file",
        str(env_file.resolve()),
        "-f",
        str(ROOT / f"compose.{role}-host.yml"),
    ]


def rendered(command: list[str]) -> dict:
    return json.loads(
        subprocess.check_output([*command, "--profile", "bootstrap", "config", "--format", "json"])
    )


def validate(role: str, model: dict) -> None:
    services = model["services"]
    service = services[role]
    if not re.fullmatch("[0-9a-f]{64}", service["labels"]["org.mosswork.expected-source"]):
        raise ValueError("Set the trusted SHA-256 of the final source archive")
    env = service["environment"]
    if env.get("MOSSWORK_RESOURCE_PROFILE", "") not in {"", "4g", "8g", "16g"}:
        raise ValueError("Unsupported resource profile")
    bind = ipaddress.ip_address(
        services["postgres" if role == "control" else "worker"]["ports"][0]["host_ip"]
    )
    if bind.is_unspecified or bind.is_loopback or bind.is_multicast or bind.is_global:
        raise ValueError("Use a private host IP for cluster services")
    if role == "worker":
        network = env.get("MOSSWORK_SANDBOX_NETWORK", "").strip().lower() or "none"
        if network not in {"none", "bridge"}:
            raise ValueError("MOSSWORK_SANDBOX_NETWORK must be none or bridge")
        origin(env["MOSSWORK_CONTROL_URL"], tls=True)
        if not NODE_ID.fullmatch(env["MOSSWORK_NODE_ID"]):
            raise ValueError("Invalid worker node ID")
        for key in ("MOSSWORK_NODE_CAPACITY", "MOSSWORK_NODE_SANDBOX_SLOTS"):
            upper = 65536 if key == "MOSSWORK_NODE_CAPACITY" else 4096
            if not 1 <= int(env[key]) <= upper:
                raise ValueError(f"{key} must be between 1 and 4096")
        tasks = int(env.get("MOSSWORK_NODE_TASKS_PER_SANDBOX", "1"))
        if not 1 <= tasks <= 4096:
            raise ValueError("MOSSWORK_NODE_TASKS_PER_SANDBOX must be between 1 and 4096")
        if int(env["MOSSWORK_NODE_CAPACITY"]) != int(env["MOSSWORK_NODE_SANDBOX_SLOTS"]) * tasks:
            raise ValueError(
                "MOSSWORK_NODE_CAPACITY must equal sandbox slots multiplied by tasks per sandbox"
            )
        match = MEMORY.fullmatch(env.get("MOSSWORK_NODE_SANDBOX_MEMORY", "256m").strip())
        if not match:
            raise ValueError(
                "MOSSWORK_NODE_SANDBOX_MEMORY must be an integer with b, k, m or g suffix"
            )
    else:
        topology = json.loads(services["initialize"]["environment"]["MOSSWORK_WORKER_URLS"])
        if (
            not isinstance(topology, dict)
            or not 1 <= len(topology) <= 16
            or not all(NODE_ID.fullmatch(node) for node in topology)
        ):
            raise ValueError("Invalid worker topology")
        origins = {origin(value) for value in topology.values()}
        primary = origin(services["web"]["environment"]["MOSSWORK_WORKER_URL"])
        if len(origins) != len(topology) or primary != origin(topology[min(topology)]):
            raise ValueError(
                "Set distinct worker origins and point the primary URL at the first sorted node ID"
            )


def preflight(role: str, model: dict) -> None:
    service = model["services"][role]
    files = {key: Path(value["file"]) for key, value in model["secrets"].items()}
    public_files = {"control_ca", "runtime_grant_public"}
    for name, path in files.items():
        if path.is_symlink() or not path.is_file() or path.stat().st_size == 0:
            raise ValueError(f"Missing regular secret file: {path}")
        info = path.stat()
        if name in public_files and not (
            info.st_mode & stat.S_IROTH
            or info.st_uid == 1000
            and info.st_mode & stat.S_IRUSR
            or info.st_gid == 1000
            and info.st_mode & stat.S_IRGRP
        ):
            raise ValueError(f"Container UID 1000 must be able to read {path}")
        if name not in public_files and (
            info.st_uid != 1000 or not info.st_mode & stat.S_IRUSR or info.st_mode & 0o077
        ):
            raise ValueError(f"Install {path} for UID 1000, mode 0400 or 0600")
    key_args = (
        ["-in", files["runtime_grant_private"]]
        if role == "control"
        else ["-pubin", "-in", files["runtime_grant_public"]]
    )
    public_der = subprocess.check_output(
        ["openssl", "pkey", *key_args, "-passin", "pass:", "-pubout", "-outform", "DER"]
    )
    if len(public_der) != 44 or not public_der.startswith(
        bytes.fromhex("302a300506032b6570032100")
    ):
        raise ValueError("The runtime grant key must be Ed25519")
    print("Runtime grant public key SHA-256:", hashlib.sha256(public_der).hexdigest())
    if role == "control":
        registry = json.loads(files["node_registry"].read_text())
        topology = json.loads(
            model["services"]["initialize"]["environment"]["MOSSWORK_WORKER_URLS"]
        )
        if (
            not isinstance(registry, dict)
            or registry.keys() != topology.keys()
            or any(
                not isinstance(value, str) or not re.fullmatch("[0-9a-f]{64}", value)
                for value in registry.values()
            )
            or len(set(registry.values())) != len(registry)
        ):
            raise ValueError("Each registered worker requires a distinct SHA-256 token digest")
    else:
        ssl.create_default_context(cafile=str(files["control_ca"]))
        if not re.fullmatch(r"[A-Za-z0-9_-]{32,256}", files["node_token"].read_text().strip()):
            raise ValueError("Invalid worker token")
        if not SOCKET.is_socket() or str(SOCKET.stat().st_gid) not in map(
            str, service["group_add"]
        ):
            raise ValueError("Check local Docker socket and MOSSWORK_DOCKER_GID")
    check_engine(role, model["services"])


def check_engine(role: str, services: dict) -> None:
    info = json.loads(subprocess.check_output([*DOCKER, "info", "--format", "{{json .}}"]))
    architectures = {"amd64", "x86_64"}
    if role == "control":
        architectures.update(("arm64", "aarch64"))
    if info["OSType"] != "linux" or info["Architecture"] not in architectures:
        raise ValueError(
            f"Unsupported Docker host for {role}: {info['OSType']}/{info['Architecture']}"
        )
    if role == "worker" and (
        info.get("MemoryLimit") is not True or info.get("SwapLimit") is not True
    ):
        raise ValueError("Worker requires MemoryLimit=true and SwapLimit=true")
    application_images = {services[role]["image"]}
    if role == "control":
        application_images.add(services["communication"]["image"])
    for image in sorted({item["image"] for item in services.values()}):
        details = json.loads(subprocess.check_output([*DOCKER, "image", "inspect", image]))[0]
        if (details["Os"], details["Architecture"]) != ("linux", "amd64"):
            raise ValueError(f"Expected linux/amd64 image: {image}")
        if (
            image in application_images
            and (details["Config"].get("Labels") or {}).get("org.mosswork.source-archive-sha256")
            != services[role]["labels"]["org.mosswork.expected-source"]
        ):
            raise ValueError(f"Image source digest differs from the final source archive: {image}")
        print(image, details["Id"])
    help_text = subprocess.check_output(
        [
            *DOCKER,
            "run",
            "--rm",
            "--platform",
            "linux/amd64",
            "--network",
            "none",
            "--pull",
            "never",
            services[role]["image"],
            "mosswork",
            "run",
            "--help",
        ],
        text=True,
    )
    if not re.search(r"\[[^\]]*\bcontrol\b[^\]]*\]", help_text):
        raise ValueError("The loaded application image must implement --role control")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    generate = commands.add_parser("credentials")
    generate.add_argument("directory", type=Path)
    generate.add_argument("nodes", nargs="+")
    for action in ("config", "preflight", "start", "bootstrap"):
        command = commands.add_parser(action)
        command.add_argument(
            "role", choices=["control"] if action == "bootstrap" else ["control", "worker"]
        )
        command.add_argument("env_file", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    if args.action == "credentials":
        credentials(args.directory, args.nodes)
        return
    for key in tuple(os.environ):
        if key.startswith(("MOSSWORK_", "COMPOSE_", "DOCKER_")) or key == "IM_APP_PASSWORD":
            del os.environ[key]
    command = compose(args.role, args.env_file)
    model = rendered(command)
    validate(args.role, model)
    if args.action != "config":
        preflight(args.role, model)
    if args.action == "bootstrap":
        volume = next(
            item
            for item in model["services"]["postgres"]["volumes"]
            if item["target"] == "/var/lib/postgresql/data"
        )
        if any(Path(volume["source"]).iterdir()):
            raise ValueError(
                "Fresh install requires an empty PostgreSQL directory. For existing data use the migration procedure."
            )
        subprocess.run([*command, "up", "-d", "--wait", "postgres"], check=True)
        subprocess.run(
            [*command, "run", "--rm", "--no-deps", "communication", "--migrate"], check=True
        )
        subprocess.run(
            [*command, "run", "--rm", "--no-deps", "initialize", "mosswork", "init"], check=True
        )
        subprocess.run([*command, "run", "--rm", "--no-deps", "initialize"], check=True)
    if args.action == "start":
        subprocess.run(
            [
                *command,
                "up",
                "-d",
                "--wait",
                "--no-build",
                "web" if args.role == "control" else "worker",
            ],
            check=True,
        )
    print(f"{args.role} {args.action} OK")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        sys.exit(str(exc))
