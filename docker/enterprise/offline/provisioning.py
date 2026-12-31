"""Manage signed, recipient-specific installation material inside the app image."""

import hashlib
import io
import ipaddress
import json
import os
import re
import secrets
import ssl
import stat
import tarfile
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from octop.infra.backend.isolation import parse_sandbox_network
from octop.infra.execution.profiles import DEFAULT_NANO_CPUS, DEFAULT_PIDS_LIMIT, sandbox_limits

PRIVATE = tuple(map(ipaddress.ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))
ROLES = ("pg", "communication", "control", "web", "edge")
NODE = re.compile(r"[a-z][a-z0-9-]{0,47}")
DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
MEMORY = re.compile(r"([1-9][0-9]*)\s*([bkmg]?)", re.IGNORECASE)
STATE = Path("/site")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def private_ip(value):
    address = ipaddress.IPv4Address(value)
    require(any(address in block for block in PRIVATE), f"Expected private IPv4: {value}")
    return str(address)


def endpoint(value):
    host, port = value.split(":")
    require(port.isdigit() and 0 < int(port) < 65536, f"Invalid port: {value}")
    return f"{private_ip(host)}:{int(port)}"


def web_endpoints(settings):
    raw = settings.get("WEB_ENDPOINTS")
    if not raw:
        return [endpoint(settings["WEB_ENDPOINT"])]
    peers = [endpoint(item.strip()) for item in raw.split(",")]
    require(len(set(peers)) == len(peers), "Duplicate WEB_ENDPOINTS")
    reserved = {settings.get(key) for key in ("CONTROL_ENDPOINT", "IM_ENDPOINT", "PG_ENDPOINT")}
    for key in ("PUBLIC_URL", "CONTROL_URL"):
        if value := settings.get(key):
            url = urlsplit(value)
            reserved.add(f"{url.hostname}:{url.port or (443 if url.scheme == 'https' else 80)}")
    require(not reserved.intersection(peers), "Conflicting WEB_ENDPOINTS")
    return peers


def memory_bytes(value):
    match = MEMORY.fullmatch(str(value).strip())
    require(match, "sandbox_memory must be a positive integer with b, k, m or g suffix")
    return int(match[1]) * {"": 1, "b": 1, "k": 1024, "m": 1024**2, "g": 1024**3}[match[2].lower()]


DEFAULT_SANDBOX_SLOTS = 30


def normalize_worker(item, resource_profile="4g"):
    require(isinstance(item, dict), "Invalid worker fields")
    item = dict(item)
    if "slots" not in item:
        item.setdefault("sandbox_slots", DEFAULT_SANDBOX_SLOTS)
    cpus = item.pop("sandbox_cpus", 1)
    nano_cpus, pids = sandbox_limits(cpus, item.pop("sandbox_pids_limit", DEFAULT_PIDS_LIMIT))
    legacy = set(item) == {"id", "ip", "port", "slots"}
    modern = set(item) == {
        "id",
        "ip",
        "port",
        "sandbox_slots",
        "tasks_per_sandbox",
        "sandbox_memory",
    }
    transitional = set(item) == {
        "id",
        "ip",
        "port",
        "slots",
        "tasks_per_sandbox",
        "sandbox_memory",
    }
    canonical = set(item) == {
        "id",
        "ip",
        "port",
        "slots",
        "sandbox_slots",
        "tasks_per_sandbox",
        "sandbox_memory",
    }
    require(legacy or modern or transitional or canonical, "Invalid worker fields")
    if legacy:
        sandbox_memory = {"4g": "256m", "8g": "384m", "16g": "512m"}[resource_profile]
        item = {
            **item,
            "sandbox_slots": item["slots"],
            "tasks_per_sandbox": 1,
            "sandbox_memory": sandbox_memory,
        }
    elif transitional:
        item = {**item, "sandbox_slots": item["slots"]}
    require(
        type(item["sandbox_slots"]) is int
        and 1 <= item["sandbox_slots"] <= 4096
        and type(item["tasks_per_sandbox"]) is int
        and 1 <= item["tasks_per_sandbox"] <= 4096,
        "Invalid worker slots",
    )
    value = memory_bytes(item["sandbox_memory"])
    require(6 * 1024**2 <= value <= 1024**5, "Invalid sandbox_memory")
    require(
        item["sandbox_slots"] * item["tasks_per_sandbox"] <= 65536,
        "Worker capacity is too large",
    )
    return {
        "id": item["id"],
        "ip": item["ip"],
        "port": item["port"],
        # Keep the old key in the normalized in-memory representation. It lets
        # existing authority files and operational tooling be read during the
        # transition while all new material also carries the split fields.
        "slots": item["sandbox_slots"],
        "sandbox_slots": item["sandbox_slots"],
        "tasks_per_sandbox": item["tasks_per_sandbox"],
        "sandbox_memory": str(item["sandbox_memory"]).strip().lower(),
        **({"sandbox_cpus": cpus} if nano_cpus != DEFAULT_NANO_CPUS else {}),
        **({"sandbox_pids_limit": pids} if pids != DEFAULT_PIDS_LIMIT else {}),
    }


def equivalent_worker(left, right, resource_profile="4g"):
    try:
        return normalize_worker(left, resource_profile) == normalize_worker(right, resource_profile)
    except (TypeError, KeyError, ValueError):
        return False


def site_origin(value, key, edge):
    # Match the complete input. urlsplit alone discards some control characters
    # and treats an empty query, userinfo or port as absent.
    match = re.fullmatch(r"(https?)://([a-zA-Z0-9.-]+)(?::([0-9]+))?/?", value, re.ASCII | re.I)
    require(match, f"Invalid {key}")
    scheme, host, port = match.groups()
    scheme, host = scheme.lower(), host.lower().removesuffix(".")
    labels = host.split(".")
    require(
        len(host) <= 253 and all(DNS_LABEL.fullmatch(label) for label in labels),
        f"Invalid {key} hostname",
    )
    if re.fullmatch(r"[0-9]+|0x[0-9a-f]*", labels[-1]):
        # Some HTTP clients accept abbreviated, octal and hex IPv4 forms.
        require(host == edge, f"{key} IP differs from EDGE_IP")
    require(host != "localhost" and not host.endswith(".localhost"), f"Invalid {key} hostname")
    if port is not None:
        require(0 < int(port) < 65536, f"Invalid {key} port")
    return f"{scheme}://{host}" + (f":{int(port)}" if port is not None else "")


def validate_data_root(value):
    require(
        re.fullmatch(r"/(?:[a-zA-Z0-9_.+-]+/)+[a-zA-Z0-9_.+-]+", value)
        and not {".", ".."}.intersection(value.split("/")),
        "Use a dedicated absolute DATA_ROOT",
    )


def sandbox_network(settings):
    return parse_sandbox_network(settings.get("MOSSWORK_SANDBOX_NETWORK"))


def config(path):
    settings = {}
    for raw in path.read_text().splitlines():
        raw = raw.strip()
        if not raw or raw.startswith("#"):
            continue
        key, value = raw.split("=", 1)
        require(key not in settings, f"Duplicate setting {key}")
        settings[key] = value.strip().removeprefix("'").removesuffix("'")
    settings["MOSSWORK_SANDBOX_NETWORK"] = sandbox_network(settings)
    require(NODE.fullmatch(settings["SITE_ID"]), "Invalid SITE_ID")
    validate_data_root(settings["DATA_ROOT"])
    local = settings.get("LOCAL_CONFIG") == "1"
    if not local:
        if (STATE / ".dynamic-workers").is_file():
            settings["DYNAMIC_WORKERS"] = "1"
        settings["EDGE_IP"] = private_ip(settings["EDGE_IP"])
    ports = set()
    pg_mode = settings.setdefault("PG_MODE", "issued")
    require(pg_mode in ("issued", "customer"), "PG_MODE must be issued or customer")
    endpoints = ["IM_ENDPOINT", "WEB_ENDPOINT", "CONTROL_ENDPOINT"]
    if pg_mode == "issued":
        endpoints.append("PG_ENDPOINT")
    else:
        require(not settings.get("PG_ENDPOINT"), "Remove PG_ENDPOINT when PG_MODE=customer")
    for key in endpoints:
        if local and not settings.get(key):
            continue
        if local and key == "PG_ENDPOINT" and settings[key].startswith("pg:"):
            continue
        addr = endpoint(settings[key])
        ports.add(addr)
        settings[key] = addr
    require(local or len(ports) == len(endpoints), "Conflicting backend ports")
    for key in ("PUBLIC_URL", "CONTROL_URL"):
        if local:
            continue  # Validated against the host's own roles in local_config.py.
        value = site_origin(settings[key], key, settings["EDGE_IP"])
        parsed = urlsplit(value)
        addr = endpoint(
            f"{settings['EDGE_IP']}:{parsed.port or (443 if parsed.scheme == 'https' else 80)}"
        )
        require(addr not in ports, f"Conflicting listener {addr}")
        ports.add(addr)
        settings[key] = value
    resource_profile = settings.get("RESOURCE_PROFILE", "")
    require(
        not resource_profile or resource_profile in ("4g", "8g", "16g"), "Invalid RESOURCE_PROFILE"
    )
    nodes = json.loads(settings["WORKERS"])
    require(
        isinstance(nodes, list) and (local or nodes) and len(nodes) <= 16, "Expected 1–16 workers"
    )
    workers = {}
    for item in nodes:
        item = normalize_worker(item, resource_profile or "4g")
        name = item["id"]
        addr = endpoint(f"{item['ip']}:{item['port']}")
        require(
            isinstance(name, str)
            and NODE.fullmatch(name)
            and name not in workers
            and name not in (*ROLES, "initialize", "im-migrate")
            and not (pg_mode == "customer" and name == "pg-preflight")
            and addr not in ports
            and type(item["sandbox_slots"]) is int
            and 1 <= item["sandbox_slots"] <= 4096,
            "Invalid/conflicting worker ID, endpoint or slots",
        )
        workers[name] = item
        ports.add(addr)
    settings["WORKERS"] = workers
    revoked = json.loads(settings.get("REVOKED_WORKERS", "[]"))
    require(
        isinstance(revoked, list)
        and all(isinstance(name, str) and name in workers for name in revoked)
        and len(set(revoked)) == len(revoked),
        "REVOKED_WORKERS must list distinct configured worker IDs",
    )
    settings["REVOKED_WORKERS"] = sorted(revoked)
    enabled = [item for name, item in workers.items() if name not in revoked]
    require(
        sum(item["sandbox_slots"] * item["tasks_per_sandbox"] for item in enabled) <= 65536,
        "Aggregate worker capacity is too large",
    )
    require(
        sum(item["sandbox_slots"] * memory_bytes(item["sandbox_memory"]) for item in enabled)
        <= 1024**5,
        "Worker sandbox memory budget is too large",
    )
    return settings


def atomic(path, content, mode=0o600, uid=0):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        existing = path.lstat()
    except FileNotFoundError:
        existing = None
    if (
        existing
        and stat.S_ISREG(existing.st_mode)
        and stat.S_IMODE(existing.st_mode) == mode
        and existing.st_uid == existing.st_gid == uid
        and path.read_bytes() == content
    ):
        return
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix="." + path.name + ".")
    try:
        with os.fdopen(fd, "wb") as output:
            output.write(content)
            output.flush()
            os.fchmod(fd, mode)
            os.fchown(fd, uid, uid)
            os.fsync(fd)
        os.replace(temp, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(temp).unlink(missing_ok=True)


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def pem(private):
    return (
        private.public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        .decode()
    )


def fingerprint(public):
    return hashlib.sha256(public.encode()).hexdigest()


def new_private_key():
    return (
        Ed25519PrivateKey.generate()
        .private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        .decode()
    )


def worker_ca(settings):
    ca = STATE / "tls/control-ca.pem"
    if urlsplit(settings["CONTROL_URL"]).scheme == "http" or not ca.exists():
        return None
    # Export only certificates even if a PEM file contains other material.
    chain = x509.load_pem_x509_certificates(ca.read_bytes())
    for cert in chain:
        constraints = cert.extensions.get_extension_for_class(x509.BasicConstraints).value
        require(constraints.ca, "Expected CA certificates in control-ca.pem")
    return b"".join(cert.public_bytes(serialization.Encoding.PEM) for cert in chain).decode()


def check_edge_tls(settings):
    for side in ("public", "control"):
        url = urlsplit(settings[side.upper() + "_URL"])
        if url.scheme == "http":
            continue
        cert_file = STATE / "tls" / f"{side}-cert.pem"
        key_file = STATE / "tls" / f"{side}-key.pem"
        # Check Nginx can load the pair without an interactive password.
        ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(cert_file, key_file, password=b"")
        cert = x509.load_pem_x509_certificates(cert_file.read_bytes())[0]
        now = datetime.now(UTC)
        require(
            cert.not_valid_before_utc <= now < cert.not_valid_after_utc,
            f"Invalid {side} certificate dates",
        )
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        try:
            address = ipaddress.ip_address(url.hostname)
        except ValueError:
            names = {name.lower() for name in san.get_values_for_type(x509.DNSName)}
            labels = url.hostname.split(".")
            matches = url.hostname in names or (
                len(labels) >= 3 and "*." + ".".join(labels[1:]) in names
            )
        else:
            matches = address in san.get_values_for_type(x509.IPAddress)
        require(matches, f"Invalid {side} certificate SAN for {url.hostname}")


def signed_routes(settings, target):
    keys = {
        "pg": ("PG_ENDPOINT",),
        "communication": ("PG_ENDPOINT", "IM_ENDPOINT"),
        "control": ("PG_ENDPOINT", "IM_ENDPOINT", "PUBLIC_URL", "CONTROL_ENDPOINT", "WORKERS"),
        "web": ("PG_ENDPOINT", "IM_ENDPOINT", "PUBLIC_URL", "CONTROL_ENDPOINT", "WEB_ENDPOINT"),
        "edge": (
            "PUBLIC_URL",
            "CONTROL_URL",
            "EDGE_IP",
            "WEB_ENDPOINT",
            "CONTROL_ENDPOINT",
            "WORKERS",
        ),
    }.get(target, ("PUBLIC_URL",))
    if settings["PG_MODE"] == "customer":
        keys = ("PG_MODE", *(key for key in keys if key != "PG_ENDPOINT"))
    routes = {key: settings[key] for key in keys}
    if target == "web":
        routes["primary_worker"] = next(iter(settings["WORKERS"].values()))
    return routes


def issue(settings, action, selected):
    store = STATE / "authority.json"
    pin = STATE / "site.fingerprint"
    customer = settings["PG_MODE"] == "customer"
    if customer:
        from customer_pg import read_connections

        db_targets, connections = read_connections(STATE)
        connection_hash = hashlib.sha256(encode(connections)).hexdigest()
    if store.exists():
        authority = json.loads(store.read_bytes())
        require(authority["site"] == settings["SITE_ID"], "Site identity mismatch")
        require(
            customer == ("customer_targets" in authority),
            "Changing database mode requires migration",
        )
        if customer:
            require(
                authority["customer_targets"] == db_targets,
                "Customer database target changed; use a reviewed migration",
            )
            require(
                action == "prepare" or authority["customer_connection_hash"] == connection_hash,
                "Customer credentials or TLS settings changed; reissue with --prepare-site",
            )
        require(
            "grant_key" in authority,
            "Legacy shared signing key; migrate the enrollment authority and independently verify the new site fingerprint",
        )
    else:
        require(action != "add-worker", "Initialize the site first")
        require(
            not any(
                path.exists()
                for path in (
                    pin,
                    STATE / "enrollment/outbox",
                    STATE / "enrollment/inbox",
                    STATE / "installed.json",
                )
            ),
            "Missing original authority; restore site backup",
        )
        authority = {
            key: secrets.token_hex(32)
            for key in (
                ("identity", "cursor", "admin")
                if customer
                else ("db", "im_db", "pg", "identity", "cursor", "admin")
            )
        }
        if customer:
            authority["customer_targets"] = db_targets
        authority.update(
            site=settings["SITE_ID"],
            tokens={},
            workers={},
            key=new_private_key(),
            grant_key=new_private_key(),
        )
    if customer:
        authority["customer_connection_hash"] = connection_hash
    key = serialization.load_pem_private_key(authority["key"].encode(), password=None)
    public = pem(key)
    require(
        not pin.exists() or pin.read_text().strip() == fingerprint(public),
        "Site fingerprint mismatch",
    )
    grant_public = pem(
        serialization.load_pem_private_key(authority["grant_key"].encode(), password=None)
    )
    print("Site fingerprint", fingerprint(public), flush=True)
    workers = settings["WORKERS"]
    known = authority["workers"]
    require(
        known.keys() == authority["tokens"].keys(), "Incomplete node authority; restore site backup"
    )
    if action == "configure-worker":
        require(
            selected in known
            and selected in workers
            and all(known[selected][k] == workers[selected][k] for k in ("id", "ip", "port"))
            and set(settings["REVOKED_WORKERS"]) == set(authority.get("revoked_workers", ())),
            "Only an existing worker's resource limits may change",
        )
    require(
        all(
            equivalent_worker(workers.get(name), entry, settings.get("RESOURCE_PROFILE") or "4g")
            for name, entry in known.items()
            if action != "configure-worker" or name != selected
        ),
        "Existing worker definition changed; use migration",
    )
    if action == "add-worker":
        require(
            selected in workers and set(workers) - set(known) <= {selected},
            "Append only the requested worker",
        )
    elif known:
        require(set(known) == set(workers), "Use add-worker to extend the site")
    revoked = set(settings["REVOKED_WORKERS"])
    reauthorized = set(authority.get("revoked_workers", ())) - revoked
    for name in workers:
        if name not in authority["tokens"] or name in reauthorized:
            authority["tokens"][name] = secrets.token_urlsafe(32)
    authority["revoked_workers"] = sorted(revoked)
    authority["workers"] = workers
    ca = worker_ca(settings)
    atomic(store, encode(authority))
    atomic(pin, (fingerprint(public) + "\n").encode())
    registry = {
        name: hashlib.sha256(token.encode()).hexdigest()
        for name, token in authority["tokens"].items()
        if name not in revoked
    }
    for target in (*ROLES, *workers):
        if customer and target == "pg":
            continue
        fields = {
            "site": settings["SITE_ID"],
            "target": target,
            "issuer": public,
            "public": grant_public,
            "routes": signed_routes(settings, target),
        }
        for field, recipients in {
            "db": ("pg", "control", "web", *workers),
            "im_db": ("pg", "communication", "control"),
            "pg": ("pg",),
            "identity": ("communication", "control", "web", *workers),
            "cursor": ("communication",),
            "admin": ("control",),
        }.items():
            if target in recipients and not (customer and field in ("db", "im_db", "pg")):
                fields[field] = authority[field]
        if customer:
            if target in ("control", "web", *workers):
                fields["business_pg"] = connections["business"]
            if target in ("control", "communication"):
                fields["communication_pg"] = connections["communication"]
        if target == "control":
            fields["key"] = authority["grant_key"]
            fields["registry"] = registry
        if target in workers:
            fields.update(
                token=authority["tokens"][target],
                worker=workers[target],
                control=settings["CONTROL_URL"],
                edge=settings["EDGE_IP"],
                im_endpoint=settings["IM_ENDPOINT"],
            )
            if not customer:
                fields["pg_endpoint"] = settings["PG_ENDPOINT"]
            if ca is not None:
                fields["ca"] = ca
        payload = encode(fields)
        require(len(payload) < 128 * 1024, "Enrollment material too large")
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as archive:
            for name, content in [("material.json", payload), ("signature", key.sign(payload))]:
                entry = tarfile.TarInfo(name)
                entry.mode = 0o600
                entry.size = len(content)
                archive.addfile(entry, io.BytesIO(content))
        atomic(STATE / "enrollment/outbox" / f"{target}.tar", buffer.getvalue())


def material(settings, target):
    require(target in ROLES or target in settings["WORKERS"], "Unknown enrollment recipient")
    if settings.get("LOCAL_CONFIG") == "1":
        from local_config import local_material

        return local_material(STATE, settings, target)
    location = "outbox" if (STATE / "authority.json").exists() else "inbox"
    with tarfile.open(STATE / "enrollment" / location / f"{target}.tar", "r:") as archive:
        members = archive.getmembers()
        require(
            [m.name for m in members] == ["material.json", "signature"]
            and all(m.isfile() and m.size < 128 * 1024 for m in members),
            "Invalid enrollment archive",
        )
        payload, signature = [archive.extractfile(member).read() for member in members]
    value = json.loads(payload)
    require("issuer" in value, "Legacy enrollment material; obtain a reissued recipient archive")
    public = value["issuer"]
    require(
        (STATE / "site.fingerprint").read_text().strip() == fingerprint(public),
        "Site fingerprint mismatch",
    )
    serialization.load_pem_public_key(public.encode()).verify(signature, payload)
    require(
        (value["site"], value["target"]) == (settings["SITE_ID"], target),
        "Enrollment recipient mismatch",
    )
    # Compare legacy slots and explicit defaults only after verifying the original bytes.
    routes = dict(value["routes"])
    profile = settings.get("RESOURCE_PROFILE") or "4g"
    if "WORKERS" in routes:
        routes["WORKERS"] = {
            name: normalize_worker(item, profile) for name, item in routes["WORKERS"].items()
        }
    if "primary_worker" in routes:
        routes["primary_worker"] = normalize_worker(routes["primary_worker"], profile)
    require(routes == signed_routes(settings, target), "Signed role configuration differs")
    if target == "control":
        # A split Control host may receive the updated site policy before its
        # reissued archive. Local policy can only narrow the signed registry.
        for name in settings["REVOKED_WORKERS"]:
            value["registry"].pop(name, None)
    if target == "edge":
        check_edge_tls(settings)
    if target in settings["WORKERS"]:
        require(
            equivalent_worker(
                value["worker"],
                settings["WORKERS"][target],
                settings.get("RESOURCE_PROFILE") or "4g",
            )
            and (
                value["control"],
                value["edge"],
                value.get("pg_endpoint"),
                value["im_endpoint"],
            )
            == (
                settings["CONTROL_URL"],
                settings["EDGE_IP"],
                settings.get("PG_ENDPOINT") or None,
                settings["IM_ENDPOINT"],
            ),
            "Signed worker configuration differs",
        )
    return value
