import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

import yaml
from checks import host_ports
from provisioning import ROLES, STATE, atomic, config, encode, issue, material, require
from render import render

BUNDLE = Path("/bundle")


def runtime_env_file(site: Path) -> Path:
    runtime = site / ".runtime"
    settings = runtime / ".env"
    require(not runtime.is_symlink() and not settings.is_symlink(), "Unexpected runtime symlink")
    legacy = site / ".env"
    original = site / "site.env"
    for path, target in ((legacy, original), (original, legacy)):
        if path.is_symlink():
            require(
                path.readlink() == Path(target.name)
                and not target.is_symlink()
                and target.is_file(),
                "Unexpected legacy configuration symlink",
            )
        elif path.exists():
            require(path.is_file(), "Invalid legacy configuration")
    if settings.exists():
        require(settings.is_file(), "Invalid runtime configuration")
        return settings
    issued = runtime / "issued.env"
    if issued.exists():
        require(issued.is_file(), "Invalid issued configuration")
        return issued
    return original if not legacy.exists() and original.exists() else legacy


def write_model(path, project, model):
    # "name" keeps bare 'docker compose ps/logs' on the installer's project.
    data = {"name": "moss-" + project, **model}
    atomic(path, yaml.safe_dump(data, sort_keys=False, allow_unicode=True).encode())


def install_clients(bundle, source, destination):
    version = (bundle / "VERSION").read_text().strip().removeprefix("v").partition("+")[0]
    expected = {
        f"mosswork-company-macos-arm64-{version}.dmg",
        f"mosswork-company-windows-amd64-{version}.exe",
    }
    records = {name + ".brand.json" for name in expected}
    checksums = {}
    for line in (bundle / "clients.sha256").read_text().splitlines():
        match = re.fullmatch(r"([a-f0-9]{64}) [ *]([^/]+)", line)
        require(
            match and match[2] in (expected | records) - checksums.keys(), "Invalid clients.sha256"
        )
        checksums[match[2]] = match[1]
    require(checksums.keys() in (expected, expected | records), "Incomplete clients.sha256")
    require(not destination.is_symlink(), "Unexpected desktop-clients symlink")
    destination.mkdir(exist_ok=True)
    destination.chmod(0o755)
    with tempfile.TemporaryDirectory(dir=destination) as stage:
        for name, digest in checksums.items():
            path = destination / name
            if path.is_file() and not path.is_symlink():
                with path.open("rb") as stream:
                    if hashlib.file_digest(stream, "sha256").hexdigest() == digest:
                        path.chmod(0o644)
                        continue
            original = source / name
            require(original.is_file() and not original.is_symlink(), f"Missing original {name}")
            copied = Path(stage) / name
            shutil.copyfile(original, copied)
            with copied.open("rb") as stream:
                require(
                    hashlib.file_digest(stream, "sha256").hexdigest() == digest,
                    f"Bad SHA-256: {name}",
                )
            copied.chmod(0o644)
        for copied in Path(stage).iterdir():
            copied.replace(destination / copied.name)
        for name in records - checksums.keys():
            (destination / name).unlink(missing_ok=True)


def storage(root, prior, selected, pending, identity, pg_seen):
    marker = root / ".moss-site"
    if marker.exists():
        require(
            not marker.is_symlink() and marker.read_bytes() == identity,
            "Data volume belongs to another site; restore matching data and credentials",
        )
        require(prior or pending, "Missing installation record; restore site backup")
    else:
        require(
            not prior and not marker.is_symlink() and not any(root.iterdir()),
            "Unknown data directory or missing original volume; restore matching backup",
        )
    stamps = STATE / "storage.json"
    saved = json.loads(stamps.read_bytes()) if stamps.exists() else {}
    require(not (set(saved) - set(prior) - set(pending)), "Missing installed role record")
    for target in selected:
        folder = root / target
        require(not folder.is_symlink(), f"Unexpected volume symlink: {folder}")
        if target not in prior:
            require(
                target in pending or not folder.exists(), f"Unrecognized existing volume: {folder}"
            )
            continue
        require(folder.is_dir(), f"Missing role volume {target}; restore backup")
        path = content_dir(folder)
        require(
            path.is_dir() and not path.is_symlink(),
            f"Missing original volume: {path}; restore backup",
        )
        if target == "pg":
            pg_id = pg_identity(path)
            if "pg" not in saved or saved["pg"] or pg_seen or any(path.iterdir()):
                require(
                    pg_id and (not saved.get("pg") or pg_id == saved["pg"]),
                    "Original PGDATA is missing, incomplete or replaced; restore the database backup",
                )
        elif target in saved:
            stamp = path / ".moss-volume"
            require(
                stamp.is_file()
                and not stamp.is_symlink()
                and stamp.read_bytes() == identity + target.encode(),
                f"Original {target} volume missing or replaced; restore {path}",
            )
        if target not in ROLES:
            boot = folder / "incarnation"
            require(
                not boot.is_symlink()
                and boot.is_file()
                and re.fullmatch("[a-f0-9]{32}", boot.read_text()),
                f"Missing original Worker incarnation: {boot}; restore backup",
            )
    return saved


def content_dir(folder):
    return folder / {"pg": "data", "communication": "media", "edge": "nginx"}.get(
        folder.name, "app"
    )


def pg_identity(path):
    version = path / "PG_VERSION"
    control = path / "global/pg_control"
    if version.is_file() and control.is_file():
        with control.open("rb") as source:
            identifier = source.read(8)
        if len(identifier) == 8 and version.read_text().strip().isdigit():
            return version.read_text().strip() + ":" + identifier.hex()
    return None


def main():
    action, role, node, release, gid, *args = sys.argv[1:]
    settings = config(runtime_env_file(STATE))
    root = Path(settings["DATA_ROOT"])
    require(str(root) == os.environ["HOST_DATA"], "DATA_ROOT differs from mounted path")
    workers = settings["WORKERS"]
    if action == "origin":
        item = workers[node]
        print(f"http://{item['ip']}:{item['port']}")
        return
    if action == "worker-urls":
        print(json.dumps({name: f"http://{w['ip']}:{w['port']}" for name, w in workers.items()}))
        return
    selected = list(dict.fromkeys(role.split(",")))
    require(set(selected) <= set(ROLES) | {"worker"}, "Unknown installation role")
    if "worker" in selected:
        require(node in workers, "Choose a configured --node")
        selected.remove("worker")
        selected.append(node)
    require(
        settings["PG_MODE"] != "customer" or "pg" not in selected,
        "Customer PG cannot run a local pg role",
    )
    record = STATE / "installed.json"
    journal = STATE / "pending-render.json"
    prior = json.loads(record.read_bytes()) if record.exists() else []
    pending = json.loads(journal.read_bytes()) if journal.exists() else []
    targets = list(dict.fromkeys([*prior, *selected]))
    local = settings.get("LOCAL_CONFIG") == "1"
    # A full retry restores already installed services before resuming a local
    # Worker's first boot. Keep its pending volume and Compose entry intact.
    resume_fixed = (
        local
        and prior
        and targets == prior
        and set(pending) - set(targets) == {settings["WORKER_ID"]}
        and set(prior) <= set(pending)
    )
    if resume_fixed:
        targets = pending
    if action == "ports":
        host_ports(settings, selected, targets)
        return
    require(
        settings["PG_MODE"] != "customer" or "pg" not in targets,
        "Existing pg role requires a database migration",
    )
    require(
        set(prior) <= set(ROLES) | workers.keys(),
        "Missing original role definition; restore the site configuration",
    )
    require(
        set(pending) <= set(targets), "Resume the interrupted installation with its original role"
    )
    fp = STATE / "site.fingerprint"
    identity = fp.read_bytes() if fp.is_file() else b""
    require(not prior or identity, "Missing original site fingerprint; restore site backup")
    require(
        prior
        or pending
        or not any((STATE / name).exists() for name in ("compose.json", "docker-compose.yml")),
        "Restore original installed.json",
    )
    saved = storage(root, prior, targets, pending, identity, bool(os.environ.get("PG_SEEN")))
    if action == "complete":
        require(
            local and pending == targets and identity,
            "请先使用原本机配置完成角色渲染和启动",
        )
        if not resume_fixed:
            atomic(record, encode(targets))
            journal.unlink()
        return
    if action in ("issue", "prepare", "add-worker", "configure-worker"):
        require(
            (STATE / "authority.json").is_file() or not (prior or pending or identity),
            "Missing original site authority; restore site backup",
        )
        issue(settings, action, node)
        return
    require(identity, "Verify the site fingerprint before installing this role")
    if action == "clients":
        require(
            "web" in [*prior, *pending] and "web" in selected,
            "Render the Web role before installing clients",
        )
        install_clients(BUNDLE, Path("/client-source"), root / "desktop-clients")
        return
    if action == "pg-ready":
        pg_id = pg_identity(root / "pg/data")
        require(pg_id, "Missing PG_VERSION or pg_control after PostgreSQL startup")
        saved["pg"] = pg_id
        atomic(STATE / "storage.json", encode(saved))
        return
    if action == "rotate":
        require(
            node in [*prior, *pending]
            and node in workers
            and re.fullmatch("[a-f0-9]{32}", args[0]),
            "Invalid recovery generation",
        )
        atomic(root / node / "incarnation", args[0].encode())
        return
    for target in targets:
        material(settings, target)
    if action == "validate":
        return
    manifest = json.loads((BUNDLE / "manifest.json").read_text())
    if action == "check-model":
        # Compose run inherits the real project's network, bind mounts and socket GID.
        # Only the source roles need a probe container. Keep generated files transient.
        scratch = Path(args[0])
        sources = [target for target in selected if target == "web" or target in workers]
        if "control" in selected:
            sources.append("control")
        for target in sources:
            if target in prior and target in workers:
                atomic(
                    scratch / target / "incarnation", (root / target / "incarnation").read_bytes()
                )
        model = render(
            settings, sources, scratch, Path(release), manifest["images"], gid, check_only=True
        )
        write_model(scratch / "docker-compose.yml", settings["SITE_ID"], model)
        return
    require(action == "render", "Unknown management action")
    atomic(journal, encode(targets))
    atomic(root / ".moss-site", identity)
    result = render(settings, targets, root, Path(release), manifest["images"], gid)
    for target in targets:
        path = content_dir(root / target)
        if target == "pg":
            saved["pg"] = pg_identity(path)
        else:
            atomic(path / ".moss-volume", identity + target.encode())
            saved[target] = True
    atomic(STATE / "storage.json", encode(saved))
    write_model(STATE / "docker-compose.yml", settings["SITE_ID"], result)
    if (STATE / "compose.json").exists():
        atomic(STATE / "compose.json", encode(result))
    if not local:
        atomic(record, encode(targets))
        journal.unlink()


if __name__ == "__main__":
    main()
