"""Local issuance and Worker enrollment for dynamic offline sites."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import secrets
from dataclasses import asdict
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import serialization

from octop import __version__
from octop.infra.db.repos.execution import ExecutionConflict, ExecutionRepo
from octop.infra.execution.node_channel import authenticate_node
from octop.infra.execution.profiles import worker_resources
from octop.infra.execution.runtime_grants import _private_key


def dynamic_workers() -> bool:
    return os.environ.get("MOSSWORK_DYNAMIC_WORKERS") == "1"


def _digest(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]{32,256}", value):
        raise ValueError("invalid_worker_credential")
    return hashlib.sha256(value.encode("ascii")).hexdigest()


def _control_site() -> str:
    site = os.environ.get("MOSSWORK_OFFLINE_SITE", "")
    url = os.environ.get("MOSSWORK_WORKER_JOIN_URL", "")
    if (
        not dynamic_workers()
        or not site
        or not url
        or not os.environ.get("MOSSWORK_RUNTIME_GRANT_PRIVATE_KEY_FILE")
    ):
        raise ExecutionConflict("dynamic_control_required")
    return site


def issue_code(repo: ExecutionRepo) -> dict[str, Any]:
    site = _control_site()
    url = os.environ["MOSSWORK_WORKER_JOIN_URL"]
    code = secrets.token_urlsafe(32)
    expires = repo.issue_join_code(site, _digest(code))
    return {"site": site, "url": url, "code": code, "expires_at": expires}


def revoke_code(repo: ExecutionRepo, code: str) -> None:
    repo.revoke_join_code(_control_site(), _digest(code))


def remove_worker(repo: ExecutionRepo, node: str) -> None:
    repo.remove_worker(_control_site(), node)


def authorized_worker(repo: ExecutionRepo, node: str, authorization: str) -> bool:
    if not dynamic_workers():
        registry = os.environ.get("MOSSWORK_NODE_REGISTRY_FILE")
        return bool(registry and authenticate_node(node, authorization, Path(registry)))
    if not authorization.startswith("Bearer "):
        return False
    try:
        return repo.accepts_worker(node, _digest(authorization[7:]))
    except ValueError:
        return False


def enroll(
    repo: ExecutionRepo,
    authorization: str,
    *,
    site: str,
    node: str,
    version: str,
    origin: str,
    resources: dict[str, Any],
    request_id: str = "",
    token: str = "",
) -> dict[str, str]:
    if not dynamic_workers() or not authorization.startswith("Bearer "):
        raise ExecutionConflict("invalid_worker_join_code")
    if site != os.environ["MOSSWORK_OFFLINE_SITE"] or version.removeprefix("v") != __version__:
        raise ExecutionConflict("worker_site_or_version_mismatch")
    if not re.fullmatch("[a-z][a-z0-9-]{0,47}", node) or node in {
        "pg",
        "web",
        "communication",
        "control",
        "edge",
        "initialize",
        "im-migrate",
        "pg-preflight",
    }:
        raise ValueError("invalid_worker_name")
    parsed = urlsplit(origin)
    ip = ipaddress.IPv4Address(parsed.hostname or "")
    if (
        not ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_unspecified
        or not parsed.port
        or origin != f"http://{ip}:{parsed.port}"
    ):
        raise ValueError("invalid_worker_address")
    if set(resources) - {
        "sandbox_slots",
        "tasks_per_sandbox",
        "sandbox_memory",
        "sandbox_cpus",
        "sandbox_pids_limit",
    }:
        raise ValueError("invalid_worker_resources")
    limits = worker_resources(json.dumps({node: resources}))[node]
    bearer = _digest(authorization[7:])
    credential = _digest(token) if request_id else bearer
    public = (
        _private_key()
        .public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        .decode("ascii")
    )
    material = {
        "site": site,
        "node": node,
        "public": public,
        "identity": Path(os.environ["MOSSWORK_IM_IDENTITY_KEY_FILE"]).read_text(encoding="utf-8"),
        "im_endpoint": urlsplit(os.environ["MOSSWORK_IM_URL"]).netloc,
        "public_url": os.environ["MOSSWORK_COMPANY_URL"],
    }
    repo.enroll_worker(
        site,
        node,
        origin,
        asdict(limits),
        credential,
        request_id=request_id,
        code_digest=bearer if request_id else "",
    )
    return material
