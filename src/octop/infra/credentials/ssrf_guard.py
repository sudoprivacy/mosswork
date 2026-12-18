"""Validate credential destinations separately from general public web requests."""

from __future__ import annotations

import ipaddress
import re
import socket
from urllib.parse import urljoin, urlsplit

from octop.infra.utils.ssrf_guard import PinnedIPTransport

SERVICE_HTTPS = "service_https"
_PRIVATE = tuple(
    ipaddress.ip_network(net)
    for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")
)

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


def normalize_path(path: str) -> str:
    text = (path or "").strip()
    if not text.startswith("/"):
        raise UnsafeBrokerUrlError("path must start with /")
    if re.search(r"%(?:2e|2f|5c|25|3f|23|0[0-9a-f]|1[0-9a-f]|7f)", text, re.I) or any(
        ord(c) < 32 or c in "?#;" for c in text
    ):
        raise UnsafeBrokerUrlError("ambiguous request path")
    if "." in text.split("/") or ".." in text or "\\" in text or "//" in text:
        raise UnsafeBrokerUrlError("path must not contain traversal sequences")
    return text


def validate_brokered_url(base_url: str, path: str, *, network_scope: str) -> str:
    """Validate + join the request URL against the pinned template origin."""
    if network_scope == SERVICE_HTTPS:
        return service_base(base_url) + normalize_path(path)
    allow_loopback = network_scope == LOOPBACK_TEST
    if network_scope not in (PUBLIC_HTTPS, LOOPBACK_TEST):
        raise UnsafeBrokerUrlError(f"unsupported network_scope: {network_scope}")
    if allow_loopback and urlsplit(base_url).scheme == "http":
        scheme = "http"
        default_port = 80
    else:
        base_url = service_base(base_url)
        scheme = "https"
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
    url = base_url.rstrip("/") + normalize_path(path)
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
    if not location or "\\" in location or any(ord(c) < 32 for c in location):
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


def _service_ip(value: str) -> None:
    addr = ipaddress.ip_address(value)
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    if str(addr) in {"fd00:ec2::254", "168.63.129.16"} or (
        _ip_is_blocked(str(addr)) and not any(addr in net for net in _PRIVATE)
    ):
        raise UnsafeBrokerUrlError("blocked service address")


def service_base(raw: str) -> str:
    """Canonical HTTPS site, including its optional deployment directory."""
    try:
        parts = urlsplit(raw)
        host = (parts.hostname or "").rstrip(".").encode("idna").decode().lower()
        port = parts.port
    except ValueError as exc:
        raise UnsafeBrokerUrlError("invalid address") from exc
    if (
        parts.scheme != "https"
        or not host
        or port == 0
        or parts.netloc.endswith(":")
        or parts.username is not None
        or any(c in raw for c in "?#\\")
        or any(ord(c) <= 32 or ord(c) == 127 for c in raw)
        or host in _BLOCKED_HOSTNAMES
        or host.endswith(".localhost")
        or not re.fullmatch(r"[a-z0-9_.:-]+", host)
    ):
        raise UnsafeBrokerUrlError("invalid address")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        if ":" in host or re.fullmatch(r"[0-9.]+", host):
            raise UnsafeBrokerUrlError("invalid host") from None
    else:
        _service_ip(host)
    authority = f"[{host}]" if ":" in host else host
    if port and port != 443:
        authority += f":{port}"
    return "https://" + authority + normalize_path(parts.path or "/").rstrip("/")


def service_transport(url: str) -> PinnedIPTransport:
    host = urlsplit(url).hostname
    if not host:
        raise UnsafeBrokerUrlError("invalid host")
    try:
        ips = [str(item[4][0]) for item in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)]
    except OSError as exc:
        raise UnsafeBrokerUrlError("unresolved host") from exc
    if not ips:
        raise UnsafeBrokerUrlError("unresolved host")
    for ip in ips:
        _service_ip(ip)
        family = socket.AF_INET6 if ":" in ip else socket.AF_INET
        with socket.socket(family, socket.SOCK_DGRAM) as probe:
            probe.connect((ip, 443))
            if probe.getsockname()[0] == ip:
                raise UnsafeBrokerUrlError("local service address")
    return PinnedIPTransport(host, ips[0])
