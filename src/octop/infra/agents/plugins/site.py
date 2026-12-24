"""Site-owned plugin snapshots. Control never imports uploaded plugin code."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import shutil
import tempfile
import time
import uuid
import zipfile
from pathlib import Path
from typing import Any

from moss_harness.plugins.manifest import PluginManifest
from moss_harness.plugins.registry import LoadedPlugin
from packaging.version import InvalidVersion, Version

from octop.infra.errors import ErrorCode, MossworkError

from .delivery import MANIFEST, _encode, apply_set, deployment_status, describe
from .manager import PluginManager, _write_global_plugin_enabled

TARGET = "execution.plugin-target"
BUNDLE = "execution.plugin-bundle"
BOOTSTRAP = "execution.plugin-bootstrap."


class Catalog(PluginManager):
    def install_path(self, source: Path, *, force: bool = False) -> LoadedPlugin:
        manifest = PluginManifest.load(source / "plugin.yaml")
        dest = self.plugins_dir / manifest.id
        if dest.resolve().parent != self.plugins_dir.resolve() or dest.name != manifest.id:
            raise MossworkError.localized(ErrorCode.PLUGIN_INVALID_ARCHIVE)
        if dest.exists():
            if not force:
                raise MossworkError.localized(
                    ErrorCode.PLUGIN_ALREADY_EXISTS, details={"id": manifest.id}
                )
            shutil.rmtree(dest)
        shutil.copytree(source, dest, symlinks=True)
        return LoadedPlugin(manifest, dest)


def _archive(root: Path, manifest: dict[str, Any]) -> bytes:
    raw = _encode(manifest)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(MANIFEST, raw)
        for name, item in manifest["plugins"].items():
            for path in item["files"]:
                relative = Path("plugins") / name / path
                archive.write(root / relative, relative.as_posix())
        for path in manifest["wheels"]:
            archive.write(root / "wheels" / path, "wheels/" + path)
    return buf.getvalue()


def _bundle(manager: PluginManager) -> tuple[dict[str, Any], bytes]:
    disabled = {item["id"] for item in manager.list_installed() if not item["enabled"]}
    root = manager.plugins_dir.parent
    manifest = describe(root, disabled)
    return manifest, _archive(root, manifest)


def _publish(repo: Any, previous: str | None, manager: PluginManager) -> bool:
    manifest, bundle = _bundle(manager)
    raw = _encode(manifest)
    digest = hashlib.sha256(raw).hexdigest()
    revision = digest + "." + uuid.uuid4().hex
    return bool(repo.publish_plugin_set(previous, revision, base64.b64encode(bundle).decode()))


def _bootstrap(repo: Any, node: str, incarnation: str, manager: PluginManager) -> None:
    manifest, bundle = _bundle(manager)
    repo.set(
        BOOTSTRAP + node,
        json.dumps(
            {
                "incarnation": incarnation,
                "manifest": manifest,
                "bundle": base64.b64encode(bundle).decode(),
                "reported_at": time.time(),
            },
            separators=(",", ":"),
        ),
    )


def _version_key(value: str) -> tuple[int, Any]:
    try:
        return (1, Version(value))
    except InvalidVersion:
        return (0, value)


def _merge_bootstrap(repo: Any, execution_repo: Any) -> bool:
    rows = [
        row
        for row in execution_repo.nodes()
        if row.get("role") == "worker"
        and row.get("state") == "ready"
        and row.get("lease_until")
        and float(row["lease_until"]) > time.time()
    ]
    snapshots: list[tuple[dict[str, Any], Path]] = []
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        for row in rows:
            raw = repo.get(BOOTSTRAP + row["node_id"])
            if not raw:
                return False
            payload = json.loads(raw)
            if payload.get("incarnation") != row.get("incarnation"):
                return False
            source = root / row["node_id"]
            source.mkdir()
            with zipfile.ZipFile(io.BytesIO(base64.b64decode(payload["bundle"]))) as archive:
                archive.extractall(source)
            snapshots.append((payload["manifest"], source))
        if not snapshots:
            return False

        chosen: dict[str, tuple[dict[str, Any], Path]] = {}
        for manifest, source in snapshots:
            for plugin_id, item in manifest["plugins"].items():
                previous = chosen.get(plugin_id)
                candidate = (item, source)
                if previous is None or (
                    _version_key(item["version"]),
                    hashlib.sha256(_encode(item["files"])).hexdigest(),
                ) > (
                    _version_key(previous[0]["version"]),
                    hashlib.sha256(_encode(previous[0]["files"])).hexdigest(),
                ):
                    chosen[plugin_id] = candidate

        merged = root / "merged"
        (merged / "plugins").mkdir(parents=True)
        (merged / "wheels").mkdir()
        plugins: dict[str, Any] = {}
        for plugin_id, (item, source) in sorted(chosen.items()):
            destination = merged / "plugins" / plugin_id
            destination.mkdir()
            for path in item["files"]:
                target = destination / path
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source / "plugins" / plugin_id / path, target)
            plugins[plugin_id] = {
                **item,
                "enabled": any(
                    manifest["plugins"].get(plugin_id, {}).get("enabled", False)
                    for manifest, _ in snapshots
                ),
            }
        wheels: dict[str, str] = {}
        for manifest, source in snapshots:
            for path, digest in manifest["wheels"].items():
                if path not in wheels or digest > wheels[path]:
                    wheels[path] = digest
                    target = merged / "wheels" / path
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(source / "wheels" / path, target)
        manifest = {"format": 1, "plugins": plugins, "wheels": wheels}
        bundle = _archive(merged, manifest)
        raw = _encode(manifest)
        revision = hashlib.sha256(raw).hexdigest() + "." + uuid.uuid4().hex
        return bool(repo.publish_plugin_set(None, revision, base64.b64encode(bundle).decode()))


def _extract(repo: Any, revision: str, root: Path) -> None:
    data = base64.b64decode(repo.get(BUNDLE))
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        raw = archive.read(MANIFEST)
        if hashlib.sha256(raw).hexdigest() != revision.split(".")[0]:
            raise ValueError("Plugin snapshot changed during read")
        archive.extractall(root)
    (root / "plugins").mkdir(exist_ok=True)
    plugins = json.loads(raw)["plugins"]
    (root / "policy.json").write_bytes(
        _encode({"plugins": {k: {"enabled": v["enabled"]} for k, v in plugins.items()}})
    )


def edit(
    services: Any,
    operation: str,
    plugin_id: str = "",
    *,
    force: bool = False,
    data: bytes = b"",
    path: str = "",
) -> Any:
    repo = services.settings_repo
    revision = repo.get(TARGET)
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        if revision:
            _extract(repo, revision, root)
        mgr = Catalog(plugins_dir=root / "plugins", config_path=root / "policy.json")
        if operation == "asset":
            return mgr.resolve_market_ui_file(plugin_id, path)
        if operation == "market":
            return mgr.list_market()
        if operation == "list":
            if not revision:
                from .delivery import shared_plugins

                return shared_plugins(services)
            nodes = [node for node in deployment_status(services)["nodes"] if node["online"]]
            rows = mgr.list_installed()
            for item in rows:
                item.pop("path", None)
                synced = [
                    n
                    for n in nodes
                    if n["online"] and n["reported"] and n.get("revision") == revision
                ]
                copies = [p for n in synced for p in n["plugins"] if p["id"] == item["id"]]
                item["loaded"] = bool(copies) and all(p["loaded"] for p in copies)
                if copies:
                    item["tools"] = copies[0]["tools"]
                item["sync_status"] = (
                    "failed"
                    if any(n.get("failed") == revision and n["online"] for n in nodes)
                    else "pending"
                    if not nodes or len(copies) < len(nodes)
                    else "ready"
                )
            return rows
        result: dict[str, Any]
        if not revision:
            raise MossworkError.localized(ErrorCode.PLUGIN_NODE_MANAGED)
        if operation in ("disable", "enable", "remove"):
            folder = mgr.plugin_dir(plugin_id)
            if (
                not folder
                or folder.resolve().parent != mgr.plugins_dir.resolve()
                or folder.name != plugin_id
            ):
                raise MossworkError.localized(ErrorCode.NOT_FOUND)
            if operation == "remove":
                shutil.rmtree(folder)
                result = {"id": plugin_id, "status": "ok"}
            else:
                _write_global_plugin_enabled(root / "policy.json", plugin_id, operation == "enable")
                result = next(p for p in mgr.list_installed() if p["id"] == plugin_id)
                result.pop("path", None)
        elif operation == "retry":
            result = {"status": "ok", "loaded": []}
        else:
            try:
                if operation == "upload":
                    archive = root / "upload.zip"
                    archive.write_bytes(data)
                    loaded = mgr.install_archive(archive, force=force)
                elif operation == "url":
                    loaded = mgr.install_url(plugin_id)
                elif operation == "install":
                    loaded = mgr.install_from_market(plugin_id, force=force)
                else:
                    raise ValueError(operation)
                result = {k: getattr(loaded.manifest, k) for k in ("id", "version", "name", "kind")}
            except MossworkError:
                raise
            except Exception as exc:
                raise MossworkError.localized(
                    ErrorCode.PLUGIN_INSTALL_FAILED, details={"reason": str(exc)}
                ) from exc
        if not _publish(repo, revision, mgr):
            raise MossworkError.localized(
                ErrorCode.PLUGIN_INSTALL_FAILED, status=409, details={"reason": "Concurrent edit"}
            )
        return result


def synchronize(
    repo: Any,
    manager: PluginManager,
    home: Path,
    revision: str | None,
    *,
    node: str = "",
    incarnation: str = "",
    execution_repo: Any | None = None,
) -> str | None:
    if not revision:
        if execution_repo is None:
            _publish(repo, None, manager)
        else:
            _bootstrap(repo, node, incarnation, manager)
            _merge_bootstrap(repo, execution_repo)
        revision = repo.get(TARGET)
        if not revision:
            return None
    assert revision
    digest = revision.split(".")[0]
    old_dir, old_config = manager.plugins_dir, manager._config_path
    try:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            _extract(repo, revision, root)
            apply_set(root, home, digest)
        release = home / "plugin-releases" / digest
        manager._plugins_dir = release / "plugins"
        manager._config_path = release / "policy.json"
        manager.load_installed(install_deps=False)
        if any(p["enabled"] and not p["loaded"] for p in manager.list_installed()):
            raise ValueError("Plugin load failed")
    except Exception:
        manager._plugins_dir, manager._config_path = old_dir, old_config
        manager.load_installed(install_deps=False)
        raise
    return revision
