"""Read deployment-local market objects with a worker cache fallback."""

from __future__ import annotations

import hashlib
import os
import ssl
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from octop.infra.utils.immutable_files import read_object, store_object


def _remote_endpoint() -> tuple[str, dict[str, str]] | None:
    origin = os.environ.get("MOSSWORK_CONTROL_URL", "").rstrip("/")
    if not origin:
        return None
    parsed = urlsplit(origin)
    if parsed.scheme == "http":
        if origin != os.environ.get("MOSSWORK_TRUSTED_HTTP_ORIGIN", ""):
            raise OSError("untrusted control HTTP origin")
        address = os.environ.get("MOSSWORK_CONTROL_HTTP_IP", "")
        if not address:
            raise OSError("missing control HTTP address")
        return f"http://{address}:{parsed.port or 80}", {"Host": parsed.netloc}
    if parsed.scheme == "https" and parsed.hostname:
        return origin, {}
    raise OSError("invalid control origin")


def _fetch_remote(root: Path, digest: str, *, limit: int) -> bytes:
    endpoint = _remote_endpoint()
    if endpoint is None:
        raise FileNotFoundError(digest)
    token_path = os.environ.get("MOSSWORK_NODE_TOKEN_FILE", "")
    node = os.environ.get("MOSSWORK_NODE_ID", "")
    if not token_path or not node:
        raise OSError("worker market credentials are unavailable")
    token = Path(token_path).read_text(encoding="ascii").strip()
    verify: bool | ssl.SSLContext = True
    ca_file = os.environ.get("MOSSWORK_CONTROL_CA_FILE")
    if ca_file:
        verify = ssl.create_default_context(cafile=ca_file)
    url, host_header = endpoint
    with httpx.Client(
        timeout=httpx.Timeout(15, connect=5), verify=verify, trust_env=False
    ) as client:
        response = client.post(
            url + "/_cluster/market/object",
            headers={"Authorization": "Bearer " + token, **host_header},
            json={"node": node, "digest": digest},
        )
    if response.status_code != 200:
        raise OSError(f"control market object request failed: {response.status_code}")
    data = response.content
    if len(data) > limit or hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("market object digest mismatch")
    store_object(root, data)
    return data


def read_market_object(root: Path, digest: str, *, limit: int = 64 * 1024 * 1024) -> bytes:
    """Read a local object, fetching and caching it from Control when absent."""
    try:
        return read_object(root, digest, limit=limit)
    except (FileNotFoundError, ValueError):
        return _fetch_remote(root, digest, limit=limit)
