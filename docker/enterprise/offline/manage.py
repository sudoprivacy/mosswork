import json
import os
import re
import sys
from pathlib import Path

from checks import host_ports
from provisioning import ROLES, STATE, atomic, config, encode, issue, material, require
from render import render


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
    settings = config(STATE / "site.env")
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
    if role in ("worker", "all-in-one"):
        require(node in workers, "Choose a configured --node")
    selected = (
        list(ROLES)
        if role in ("all-in-one", "control-host")
        else ([] if role == "worker" else [role])
    )
    if role in ("all-in-one", "worker"):
        selected.append(node)
    if action == "ports":
        host_ports(settings, selected)
        return

    record = STATE / "installed.json"
    journal = STATE / "pending-render.json"
    prior = json.loads(record.read_bytes()) if record.exists() else []
    pending = json.loads(journal.read_bytes()) if journal.exists() else []
    targets = list(dict.fromkeys([*prior, *selected]))
    require(
        set(prior) <= set(ROLES) | workers.keys(),
        "Missing original role definition; restore site.env",
    )
    require(
        set(pending) <= set(targets), "Resume the interrupted installation with its original role"
    )
    fp = STATE / "site.fingerprint"
    identity = fp.read_bytes() if fp.is_file() else b""
    require(not prior or identity, "Missing original site fingerprint; restore site backup")
    require(
        prior or pending or not (STATE / "compose.json").exists(), "Restore original installed.json"
    )
    saved = storage(root, prior, targets, pending, identity, bool(os.environ.get("PG_SEEN")))
    if action in ("issue", "add-worker"):
        require(
            (STATE / "authority.json").is_file() or not (prior or pending or identity),
            "Missing original site authority; restore site backup",
        )
        issue(settings, action, node)
        return
    require(identity, "Verify the site fingerprint before installing this role")
    if action == "pg-ready":
        pg_id = pg_identity(root / "pg/data")
        require(pg_id, "Missing PG_VERSION or pg_control after PostgreSQL startup")
        saved["pg"] = pg_id
        atomic(STATE / "storage.json", encode(saved))
        return
    if action == "rotate":
        require(
            node in prior and node in workers and re.fullmatch("[a-f0-9]{32}", args[0]),
            "Invalid recovery generation",
        )
        atomic(root / node / "incarnation", args[0].encode())
        return
    for target in targets:
        material(settings, target)
    if action == "validate":
        return
    manifest = json.loads(Path("/bundle/manifest.json").read_text())
    if action == "check-model":
        # Compose run inherits the real project's network, bind mounts and socket GID.
        # Only the source roles need a probe container. Keep generated files transient.
        scratch = Path(args[0])
        sources = [target for target in selected if target == "web" or target in workers]
        for target in sources:
            if target in prior and target in workers:
                atomic(
                    scratch / target / "incarnation", (root / target / "incarnation").read_bytes()
                )
        model = render(settings, sources, scratch, Path(release), manifest["images"], gid)
        atomic(scratch / "compose.json", encode(model))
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
    atomic(STATE / "compose.json", encode(result))
    atomic(record, encode(targets))
    journal.unlink()


if __name__ == "__main__":
    main()
