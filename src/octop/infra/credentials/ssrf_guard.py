"""Broker-only URL validation (CWE-918).

Distinct from the harness agent-fetch guard on purpose: brokered URLs come
from admin-defined templates (a fixed https origin), so this module pins the
request to that origin, re-resolves DNS on every hop and follows no implicit
redirects. ``network_scope="loopback_test"`` additionally permits plain-http
loopback targets so the E2E suite can use a local server; production templates
stay on ``public_https``.
"""

from __future__ import annotations

import ipaddress
import re
import socket
from urllib.parse import urljoin, urlsplit

_BLOCKED_HOSTNAMES = frozenset(
    {"localhost", "metadata.google.internal", "metadata.goog", "host.docker.internal"}
)
_BLOCKED_HOST_SUFFIXES = (".local", ".localhost", ".internal", ".lan")

PUBLIC_HTTPS = "public_https"
LOOPBACK_TEST = "loopback_test"


class UnsafeBrokerUrlError(ValueError):
    """Raised when a brokered request must not reach the network."""


def _ip_is_blocked(ip_str: str) -> bool:
    addr = ipaddress.ip_address(ip_str)
    if addr.version == 6 and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return (
        not addr.is_global
        or addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_reserved
        or addr.is_multicast
        or addr.is_unspecified
    )


def _check_dns(host: str, *, allow_loopback: bool) -> None:
    """Every resolved record must pass the policy (DNS-rebinding defence)."""
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as exc:
        raise UnsafeBrokerUrlError(f"cannot resolve {host}") from exc
    for info in infos:
        ip = str(info[4][0])
        if _ip_is_blocked(ip):
            if allow_loopback and ipaddress.ip_address(ip).is_loopback:
                continue
            raise UnsafeBrokerUrlError(f"{host} resolves to a blocked address")


def _origin_of(base_url: str) -> tuple[str, str, int]:
    """Return (scheme, host, port) of the fixed template origin."""
    parsed = urlsplit(base_url)
    if parsed.scheme not in ("https",):
        raise UnsafeBrokerUrlError("template base_url must be https")
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host or parsed.username or parsed.path not in ("", "/"):
        raise UnsafeBrokerUrlError("template base_url must be a bare origin")
    port = parsed.port or 443
    return parsed.scheme, host, port


def normalize_path(path: str) -> str:
    text = (path or "").strip()
    if not text.startswith("/"):
        raise UnsafeBrokerUrlError("path must start with /")
    if re.search(r"%(?:2e|2f|5c|25|3f|23|0[0-9a-f]|1[0-9a-f]|7f)", text, re.I) or any(
        ord(c) < 32 or c in "?#;" for c in text
    ):
        raise UnsafeBrokerUrlError("ambiguous request path")
    if ".." in text or "\\" in text or "//" in text:
        raise UnsafeBrokerUrlError("path must not contain traversal sequences")
    return text


def validate_brokered_url(base_url: str, path: str, *, network_scope: str) -> str:
    """Validate + join the request URL against the pinned template origin."""
    allow_loopback = network_scope == LOOPBACK_TEST
    if network_scope not in (PUBLIC_HTTPS, LOOPBACK_TEST):
        raise UnsafeBrokerUrlError(f"unsupported network_scope: {network_scope}")
    if allow_loopback and urlsplit(base_url).scheme == "http":
        scheme = "http"
        default_port = 80
    else:
        scheme, _host, _port = _origin_of(base_url)
        default_port = 443
    parsed_base = urlsplit(base_url)
    host = (parsed_base.hostname or "").lower().rstrip(".")
    if not host:
        raise UnsafeBrokerUrlError("base_url missing host")
    if (
        host in _BLOCKED_HOSTNAMES or any(host.endswith(s) for s in _BLOCKED_HOST_SUFFIXES)
    ) and not allow_loopback:
        raise UnsafeBrokerUrlError("blocked hostname")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        _check_dns(host, allow_loopback=allow_loopback)
    else:
        if _ip_is_blocked(host) and not (allow_loopback and ipaddress.ip_address(host).is_loopback):
            raise UnsafeBrokerUrlError("blocked address")
    url = urljoin(base_url.rstrip("/"), normalize_path(path))
    parsed = urlsplit(url)
    if (parsed.hostname or "").lower().rstrip(".") != host:
        raise UnsafeBrokerUrlError("request escaped the template origin")
    if parsed.port and parsed.port != (parsed_base.port or default_port):
        raise UnsafeBrokerUrlError("port mismatch with the template origin")
    if parsed.scheme != scheme:
        raise UnsafeBrokerUrlError("scheme mismatch with the template origin")
    return url


def validate_redirect(location: str, base_url: str, *, network_scope: str) -> str | None:
    """Resolve a redirect target; None when it must be refused."""
    if not location:
        return None
    target = urljoin(base_url, location)
    parsed, base = urlsplit(target), urlsplit(base_url)
    if (
        parsed.scheme != base.scheme
        or parsed.hostname != base.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
    ):
        return None
    try:
        default_port = 443 if base.scheme == "https" else 80
        if (parsed.port or default_port) != (base.port or default_port):
            return None
        normalize_path(parsed.path)
    except ValueError:
        return None
    return target
