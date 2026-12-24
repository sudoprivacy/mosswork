"""Build and activate an immutable, operator-delivered plugin set on one Worker."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from importlib import metadata
from pathlib import Path
from typing import Any

from moss_harness.plugins.loader import discover_plugin_dirs, load_plugin_dir
from moss_harness.plugins.manifest import PluginManifest
from packaging.requirements import Requirement

MANIFEST = "plugin-set.json"


def _files(root: Path) -> dict[str, str]:
    hashes = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise ValueError(f"Unexpected symbolic link: {path.name}")
        if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc":
            with path.open("rb") as stream:
                hashes[path.relative_to(root).as_posix()] = hashlib.file_digest(
                    stream, "sha256"
                ).hexdigest()
    return hashes


def describe(root: Path, disabled: set[str]) -> dict[str, Any]:
    folders = root / "plugins"
    if folders.is_symlink() or (root / "wheels").is_symlink() or not folders.is_dir():
        raise ValueError("Expected a regular plugins directory")
    for entry in folders.iterdir():
        if entry.is_symlink() or (
            entry.is_dir() and entry.name != "__pycache__" and not (entry / "plugin.yaml").is_file()
        ):
            raise ValueError(f"Unexpected plugin directory: {entry.name}")
    plugins = {}
    for directory in discover_plugin_dirs(root / "plugins"):
        manifest = PluginManifest.load(directory / "plugin.yaml")
        if directory.name != manifest.id:
            raise ValueError(f"Directory and plugin ID differ: {directory.name}")
        plugins[manifest.id] = {
            "version": manifest.version,
            "enabled": manifest.id not in disabled,
            "files": _files(directory),
        }
    if disabled - plugins.keys():
        raise ValueError("Unknown disabled plugin")
    wheels = _files(root / "wheels")
    if any("/" in name or not name.endswith(".whl") for name in wheels):
        raise ValueError("Provide only wheel files in wheels/")
    return {"format": 1, "plugins": plugins, "wheels": wheels}


def _encode(value: Any) -> bytes:
    return (
        json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":")) + "\n"
    ).encode()


def pack_set(source: Path, destination: Path, disabled: set[str]) -> str:
    if not (source / "plugins").is_dir() or destination.exists():
        raise ValueError("Provide a source with plugins/ and a new destination")
    manifest = describe(source, disabled)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as temp:
        stage = Path(temp) / "set"
        _copy_set(source, stage, manifest)
        raw = _encode(manifest)
        (stage / MANIFEST).write_bytes(raw)
        stage.rename(destination)
    return hashlib.sha256(raw).hexdigest()


def _copy_set(source: Path, stage: Path, manifest: dict[str, Any]) -> None:
    (stage / "plugins").mkdir(parents=True)
    directories = [
        (Path("plugins") / name, item["files"]) for name, item in manifest["plugins"].items()
    ]
    directories.append((Path("wheels"), manifest["wheels"]))
    for directory, files in directories:
        for name, expected in files.items():
            relative = directory / name
            dest = stage / relative
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source / relative, dest)
            with dest.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
                    raise ValueError(f"Plugin delivery checksum mismatch: {relative}")


def use_dependencies(release: Path) -> None:
    vendor = release / "dependencies"
    if vendor.is_dir():
        sys.path.append(str(vendor))


def _verify_plugins(release: Path) -> None:
    use_dependencies(release)
    for directory in discover_plugin_dirs(release / "plugins"):
        manifest = PluginManifest.load(directory / "plugin.yaml")
        requirements = list(manifest.requires)
        req_file = directory / "requirements.txt"
        if req_file.is_file():
            requirements.extend(
                line.strip()
                for line in req_file.read_text().splitlines()
                if line.strip() and not line.lstrip().startswith("#")
            )
        for spec in requirements:
            req = Requirement(spec)
            if req.marker and not req.marker.evaluate():
                continue
            if req.url or not req.specifier.contains(metadata.version(req.name), prereleases=True):
                raise ValueError(f"Unsatisfied offline dependency for {manifest.id}: {req.name}")
        load_plugin_dir(directory, install_deps=False)


def apply_set(source: Path, home: Path, expected: str) -> None:
    raw = (source / MANIFEST).read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError("Plugin set SHA-256 mismatch")
    manifest = json.loads(raw)
    disabled = {name for name, item in manifest["plugins"].items() if item["enabled"] is False}
    if _encode(describe(source, disabled)) != raw:
        raise ValueError("Plugin files, versions or dependencies differ from the approved manifest")
    releases = home / "plugin-releases"
    releases.mkdir(exist_ok=True)
    import fcntl  # Workers use Linux. Serialize competing local installations.

    with (
        (releases / ".install.lock").open("a") as lock,
        tempfile.TemporaryDirectory(dir=releases) as temp,
    ):
        fcntl.flock(lock, fcntl.LOCK_EX)
        stage = Path(temp) / "set"
        target = releases / expected
        if not target.exists():
            _copy_set(source, stage, manifest)
            wheels = sorted((stage / "wheels").glob("*.whl"))
            if wheels:
                uv = shutil.which("uv")
                installer = (
                    [uv, "pip", "install", "--offline"]
                    if uv
                    else [sys.executable, "-m", "pip", "install"]
                )
                subprocess.run(
                    [
                        *installer,
                        "--no-index",
                        "--no-deps",
                        "--target",
                        str(stage / "dependencies"),
                        *map(str, wheels),
                    ],
                    check=True,
                )
            (stage / MANIFEST).write_bytes(raw)
            (stage / "policy.json").write_bytes(
                _encode(
                    {
                        "plugins": {
                            k: {"enabled": v["enabled"]} for k, v in manifest["plugins"].items()
                        }
                    }
                )
            )
            _verify_plugins(stage)
            stage.rename(target)
        else:
            if (target / MANIFEST).read_bytes() != raw or _encode(
                describe(target, disabled)
            ) != raw:
                raise ValueError("Installed plugin set changed on disk")
            _verify_plugins(target)
        link = Path(temp) / "current"
        link.symlink_to(expected, target_is_directory=True)
        os.replace(link, releases / "current")


def managed_site(services: Any) -> bool:
    nodes = services.execution_repo.topology()
    return len(nodes) > 1 or any(
        (report := services.settings_repo.get("execution.plugin-report." + node))
        and json.loads(report).get("set")
        for node in nodes
    )


def node_report(manager: Any) -> dict[str, Any]:
    root = manager.plugins_dir
    managed = (root.parent / MANIFEST).is_file() and root.parent.parent.name == "plugin-releases"
    plugins = []
    for item in manager.list_installed():
        published = {key: value for key, value in item.items() if key not in {"path", "error"}}
        published["sha256"] = hashlib.sha256(_encode(_files(root / item["id"]))).hexdigest()
        plugins.append(published)
    return {"set": root.parent.name if managed else None, "plugins": plugins}


def compare_reports(nodes: list[dict[str, Any]]) -> dict[str, list[str]]:
    catalogs = [
        {p["id"]: p for p in node["plugins"]}
        for node in nodes
        if node["online"] and node["reported"]
    ]
    differences: dict[str, list[str]] = {}
    for name in sorted({name for catalog in catalogs for name in catalog}):
        copies = [catalog[name] for catalog in catalogs if name in catalog]
        issues = []
        if len(copies) != len(catalogs):
            issues.append("missing")
        for field in ("version", "sha256", "enabled", "loaded"):
            if len({p.get(field) for p in copies}) > 1:
                issues.append(field)
        if issues:
            differences[name] = issues
    return differences


def deployment_status(services: Any) -> dict[str, Any]:
    nodes: list[dict[str, Any]] = []
    registered = {row["node_id"]: row for row in services.execution_repo.nodes()}
    for node in services.execution_repo.topology():
        row = registered.get(node)
        raw = services.settings_repo.get("execution.plugin-report." + node)
        report = json.loads(raw) if raw else {}
        same_boot = bool(row and report.get("incarnation") == row["incarnation"])
        reported_at = report.get("reported_at") if same_boot else None
        current = bool(reported_at and time.time() - reported_at <= 180)
        nodes.append(
            {
                "node": node,
                "online": bool(
                    row and services.execution_repo.node_ready(node, row["incarnation"])
                ),
                "reported": current,
                "revision": report.get("revision") if current else None,
                "failed": report.get("failed") if current else None,
                "reported_at": reported_at,
                "set": report.get("set") if current else None,
                "plugins": report.get("plugins", []) if current else [],
            }
        )
    differences = compare_reports(nodes)
    sets = {node["set"] for node in nodes if node["online"] and node["reported"]}
    return {
        "managed": managed_site(services),
        "nodes": nodes,
        "set_mismatch": len(sets) > 1,
        "differences": differences,
    }


def shared_plugins(services: Any) -> list[dict[str, Any]]:
    """List plugins with the same content across available workers."""
    online = [row for row in deployment_status(services)["nodes"] if row["online"]]
    if not online or any(not row["reported"] for row in online):
        return []
    by_node = [{p["id"]: p for p in row["plugins"]} for row in online]
    result = []
    for plugin_id, item in by_node[0].items():
        copies = [catalog.get(plugin_id) for catalog in by_node]
        if all(
            copy and copy["sha256"] == item["sha256"] and copy.get("version") == item.get("version")
            for copy in copies
        ):
            result.append(
                {
                    **item,
                    "enabled": all(copy and copy["enabled"] for copy in copies),
                    "loaded": all(copy and copy["loaded"] for copy in copies),
                }
            )
    return result
