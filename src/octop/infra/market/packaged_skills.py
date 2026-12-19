"""Offline skills supplied with mosswork, published on control-plane startup."""

from __future__ import annotations

import hashlib
from pathlib import Path

from octop.infra.db.services import SharedServices
from octop.infra.market import skillhub_defaults
from octop.infra.market.defaults import DefaultRelease, publish_packaged_release
from octop.infra.market.packages import parse_package
from octop.infra.utils.immutable_files import store_object

PACKAGES = Path(__file__).with_name("bundled_skills")


def seed_packaged_skills(services: SharedServices, root: Path | None = None) -> int:
    seeded = 0
    objects = services.paths.root / "resource-market" / "objects"
    for archive in sorted((root or PACKAGES).glob("*.zip")):
        if archive.name.startswith("."):
            continue
        slug, _, version = archive.stem.rpartition("-")
        resource_id = f"mosswork-skill-{slug}"
        state = services.resource_market_repo.bundled_version_state(slug, version)
        if state:
            if state["owner_user_id"] is not None or state["resource_id"] != resource_id:
                continue
            if digest := state["object_sha256"]:
                if not (objects / digest).is_file():
                    payload = archive.read_bytes()
                    if hashlib.sha256(payload).hexdigest() != digest:
                        raise ValueError(f"Bundled market version has changed: {archive.name}")
                    store_object(objects, payload)
                continue
        payload = archive.read_bytes()
        package = parse_package(payload)
        manifest = package.manifest
        if (manifest.kind, manifest.slug, manifest.version) != ("skill", slug, version):
            raise ValueError(f"Bundled market archive does not match its filename: {archive.name}")
        release = DefaultRelease(resource_id, slug, "skill", package)
        seeded += publish_packaged_release(
            services,
            release,
            payload,
            recommend_update=False,
            upgrade_from={("zentao-cli", "1.0.3"): "1.0.2", ("shareone", "1.9.4"): "1.9.3"}.get(
                (slug, version)
            ),
        )
    return seeded


def seed_startup_market(services: SharedServices) -> None:
    skillhub_defaults.seed_skillhub_market(services)
    seed_packaged_skills(services)
