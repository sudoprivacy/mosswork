"""Inventory offline Worker resources, reconcile whole snapshots and import a reviewed plan."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from dataclasses import asdict
from pathlib import Path
from typing import Any

from octop.config import load_config
from octop.infra.db.factory import open_database
from octop.infra.db.services import SharedServices, build_shared_services
from octop.infra.knowledge.files import import_legacy_document
from octop.infra.shared_resources import (
    CHUNK_SIZE,
    SharedResources,
    describe_file,
    describe_tree,
    enabled,
)
from octop.infra.utils.paths import PathLayout

Json = dict[str, Any]


def digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def inventory(services: SharedServices) -> dict[str, tuple[Any, Path]]:
    paths = services.paths
    rows: dict[str, tuple[Any, Path]] = {}
    for package in services.skill_package_repo.list_all():
        rows[f"skill_package:{package.id}"] = package, paths.skill_packages_dir / package.id
    for expert in services.published_expert_repo.list_all():
        rows[f"published_expert:{expert.id}"] = expert, paths.published_experts_dir / expert.id
    for base in services.knowledge_repo.list_all():
        for doc in services.knowledge_repo.list_documents(base.id):
            if not doc.is_dir:
                path = (
                    paths.knowledge_dir
                    / base.id
                    / "docs"
                    / f"{doc.id}{Path(doc.filename).suffix.lower()}"
                )
                rows[f"knowledge:{doc.id}"] = doc, path
    return rows


def _shared(services: SharedServices, store: SharedResources, kind: str, key: str) -> str:
    if kind == "knowledge":
        source = services.knowledge_repo.source_manifest(key)
        return digest(source) if source is not None else ""
    version = store.version(kind, key)
    if version:
        return digest(json.loads(store.versions.manifest(kind, key, version)))
    return "withdrawn" if store.has_history(kind, key) else ""


def _local(kind: str, row: Any, path: Path, root: Path) -> Json:
    if not path.is_relative_to(root) or ".." in path.parts:
        raise ValueError("invalid resource path")
    for parent in (path, *path.parents):
        if parent == root:
            break
        if parent.is_symlink():
            raise ValueError("symbolic link in resource path")
    if not path.exists():
        return {}
    if kind == "knowledge":
        file = describe_file(path)
        if row.byte_size != file["size"] or row.content_hash not in ("", file["sha256"]):
            raise ValueError("original differs from DB")
        return dict(file)
    tree = describe_tree(path)
    if kind == "published_expert":
        manifest = json.loads((path / "manifest.json").read_text(encoding="utf-8"))
        if not isinstance(manifest, dict) or manifest.get("id") != row.slug:
            raise ValueError("expert manifest does not match catalog")
    else:
        count = sum(
            1
            for name in tree
            if name.startswith("skills/")
            and name.endswith("/SKILL.md")
            and len(Path(name).parts) == 3
            and tree[name] is not None
        )
        if count != row.skill_count or not (path / "skills").is_dir():
            raise ValueError("incomplete skill package")
    return dict(tree)


def scan(services: SharedServices, node: str) -> Json:
    store = SharedResources(services)
    workers = sorted(services.execution_repo.topology())
    if node not in workers:
        raise ValueError("not a configured Worker")
    items: Json = {}
    for name, (row, path) in inventory(services).items():
        kind, key = name.split(":", 1)
        entry = items[name] = {
            "metadata": digest(asdict(row)),
            "shared": _shared(services, store, kind, key),
        }
        try:
            entry["local"] = _local(kind, row, path, services.paths.root)
        except (OSError, ValueError) as exc:
            entry["error"] = str(exc)
    return {"node": node, "workers": workers, "items": items}


def plan(scans: list[Json]) -> Json:
    workers = scans[0]["workers"]
    if sorted(scan["node"] for scan in scans) != workers or any(
        scan["workers"] != workers for scan in scans
    ):
        raise ValueError("expected exactly one scan for each configured Worker")
    snapshots = {scan["node"]: scan["items"] for scan in scans}
    items: Json = {}
    for name in sorted(set().union(*(entries.keys() for entries in snapshots.values()))):
        replicas = {node: snapshots[node].get(name, {}) for node in workers}
        first = replicas[workers[0]]
        candidates = {
            node: digest(data["local"]) for node, data in replicas.items() if data.get("local")
        }
        errors = {node: data["error"] for node, data in replicas.items() if data.get("error")}
        item = items[name] = {"copies": candidates, "errors": errors}
        if any(
            not data
            or (data["metadata"], data["shared"]) != (first.get("metadata"), first.get("shared"))
            for data in replicas.values()
        ):
            item["state"] = "catalog_changed"
        elif first["shared"]:
            item["state"] = "shared" if first["shared"] != "withdrawn" else "withdrawn"
            item["differs"] = [
                node for node, value in candidates.items() if value != first["shared"]
            ]
        elif errors or len(set(candidates.values())) > 1:
            item["state"] = "conflict"
        elif not candidates:
            item["state"] = "missing"
        else:
            node = next(iter(candidates))
            local = replicas[node]["local"]
            item.update(state="ready", node=node, metadata=first["metadata"], manifest=local)
    return {
        "workers": workers,
        "items": items,
        "unique_chunk_bytes": sum(chunk_sizes(items).values()),
    }


def chunk_sizes(items: Json) -> dict[str, int]:
    chunks: dict[str, int] = {}
    for name, item in items.items():
        if item["state"] != "ready":
            continue
        local = item["manifest"]
        files = [local] if name.startswith("knowledge:") else local.values()
        for file in files:
            if file:
                for index, key in enumerate(file["chunks"]):
                    chunks[key] = min(CHUNK_SIZE, file["size"] - index * CHUNK_SIZE)
    return chunks


def apply(services: SharedServices, node: str, report: Json, approved: str) -> Json:
    if digest(report) != approved:
        raise ValueError("plan digest mismatch")
    if (
        sorted(services.execution_repo.topology()) != report["workers"]
        or node not in report["workers"]
    ):
        raise ValueError("Worker topology changed")
    store = SharedResources(services)
    known = inventory(services)
    result = {}
    for name, item in report["items"].items():
        if item["state"] != "ready" or item["node"] != node:
            continue
        if name not in known:
            raise ValueError(f"{name}: catalog entry disappeared")
        row, path = known[name]
        kind, key = name.split(":", 1)
        manifest = item["manifest"]
        existing = _shared(services, store, kind, key)
        if existing == digest(manifest):
            result[name] = "already_shared"
            continue
        if existing or digest(asdict(row)) != item["metadata"]:
            raise ValueError(f"{name}: catalog changed")
        if not manifest or _local(kind, row, path, services.paths.root) != manifest:
            raise ValueError(f"{name}: local data changed")
        if kind == "knowledge":
            import_legacy_document(services, row.kb_id, key, manifest["sha256"])
        else:
            uploaded = describe_tree(path, store.put_file)
            if uploaded != manifest:
                raise ValueError(f"{name}: changed during upload")
            from octop.infra.utils.ulid import new_ulid

            if not store.versions.switch(kind, key, None, new_ulid(), json.dumps(uploaded), None):
                raise ValueError(f"{name}: concurrent publication")
        result[name] = "imported"
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("scan")
    commands.add_parser("plan").add_argument("scans", type=Path, nargs="+")
    execute = commands.add_parser("apply")
    execute.add_argument("plan", type=Path)
    execute.add_argument("--approve", required=True, help="reviewed plan digest")
    args = parser.parse_args()
    if args.action == "plan":
        report = plan([json.loads(path.read_text(encoding="utf-8")) for path in args.scans])
        output = {"plan": report, "sha256": digest(report)}
    else:
        paths = PathLayout.from_env()
        config = load_config(paths.config)
        db = open_database(config, paths)
        try:
            services = build_shared_services(db=db, paths=paths, config=config)
            if not enabled(services):
                raise ValueError("requires a PostgreSQL site with configured Workers")
            node = os.environ["MOSSWORK_NODE_ID"]
            if args.action == "scan":
                output = scan(services, node)
            else:
                reviewed = json.loads(args.plan.read_text(encoding="utf-8"))["plan"]
                output = apply(services, node, reviewed, args.approve)
        finally:
            db.close()
    print(json.dumps(output, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
