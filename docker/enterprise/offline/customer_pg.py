"""Read two customer-owned PostgreSQL connections on the offline site signer."""

import ipaddress
import json
import re
import stat
from pathlib import Path
from urllib.parse import parse_qsl, quote, unquote, unquote_plus, urlencode, urlsplit, urlunsplit

from cryptography import x509
from cryptography.hazmat.primitives import serialization


def host_name(value):
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        labels = value.rstrip(".").lower().split(".")
        if len(value) > 254 or not all(
            re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels
        ):
            raise ValueError("invalid PostgreSQL host") from None
        return ".".join(labels)


def connection(entry, purpose, root, *, local=False):
    if not isinstance(entry, dict):
        raise ValueError("expected connection object")
    if set(entry) == {"url"}:
        url = entry["url"]
    else:
        required = {"host", "port", "database", "user", "password"}
        if not required <= entry.keys() <= required | {"sslmode"}:
            raise ValueError("expected url or connection fields")
        host = host_name(entry["host"])
        port = entry["port"]
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("invalid PostgreSQL port")
        if ":" in host:
            host = f"[{host}]"
        user, password, database = (
            quote(entry[k], safe="") for k in ("user", "password", "database")
        )
        url = f"postgresql://{user}:{password}@{host}:{port}/{database}"
        if "sslmode" in entry:
            url += "?" + urlencode({"sslmode": entry["sslmode"]})
    if not isinstance(url, str) or any(ch.isspace() or ord(ch) < 32 for ch in url):
        raise ValueError("invalid PostgreSQL URL")
    parsed = urlsplit(url)
    if (
        parsed.scheme not in {"postgres", "postgresql"}
        or not parsed.username
        or not parsed.password
        or not parsed.hostname
        or not parsed.path[1:]
        or "/" in parsed.path[1:]
        or parsed.fragment
        or re.search(r"%(?![0-9a-fA-F]{2})|%00", url)
        or parsed.port == 0
    ):
        raise ValueError("invalid PostgreSQL URL")
    target = [host_name(parsed.hostname), parsed.port or 5432, unquote(parsed.path[1:])]
    pairs = parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=True)
    options = dict(pairs)
    # All consumers (libpq, pgx and preflight) must connect to the signed URI target.
    if len(pairs) != len(options) or options.keys() & {
        "host",
        "hostaddr",
        "port",
        "dbname",
        "database",
        "user",
        "password",
        "service",
        "servicefile",
    }:
        raise ValueError("ambiguous PostgreSQL URL")
    if options.get("sslmode", "prefer") not in {
        "disable",
        "allow",
        "prefer",
        "require",
        "verify-ca",
        "verify-full",
    }:
        raise ValueError("invalid sslmode")
    material = {"url": url}
    ca = root / "pg-ca" / f"{purpose}.pem"
    if not local and ca.is_file():
        chain = x509.load_pem_x509_certificates(ca.read_bytes())
        if not chain:
            raise ValueError("empty PostgreSQL CA")
        material["ca"] = b"".join(
            c.public_bytes(serialization.Encoding.PEM) for c in chain
        ).decode()
        # Keep provider options byte-for-byte, including libpq's literal "+" in a value.
        query = [
            part
            for part in parsed.query.split("&")
            if part and unquote_plus(part.partition("=")[0]) != "sslrootcert"
        ]
        query.append(f"sslrootcert=/run/secrets/{purpose}-pg-ca.pem")
        material["url"] = urlunsplit(parsed._replace(query="&".join(query)))
    elif "sslrootcert" in options and options["sslrootcert"] != "system":
        raise ValueError("missing PostgreSQL CA")
    return target, material


def read_connections(root: Path):
    path = root / "customer-pg.json"
    if not path.is_file() or path.is_symlink() or stat.S_IMODE(path.stat().st_mode) & 0o077:
        raise ValueError("Install customer-pg.json with mode 0600 on the signer")
    try:
        entries = json.loads(path.read_bytes())
    except ValueError:
        raise ValueError("Invalid customer-pg.json") from None
    if not isinstance(entries, dict) or set(entries) != {"business", "communication"}:
        raise ValueError("customer-pg.json requires business and communication connections")
    targets, materials = {}, {}
    for purpose, entry in entries.items():
        try:
            targets[purpose], materials[purpose] = connection(entry, purpose, root)
        except (AttributeError, TypeError, ValueError, OSError):
            raise ValueError(f"Invalid {purpose} connection or CA in customer-pg.json") from None
    if targets["business"] == targets["communication"]:
        raise ValueError("Business and communication require distinct databases")
    return targets, materials
