"""Local install checks. Role probes also run on stdin inside the Compose service."""

import errno
import hashlib
import json
import os
import socket
import ssl
import struct
import sys
from pathlib import Path
from urllib.parse import urlsplit

# Edge and Workers use the configured host ports inside their containers too.
CONTAINER_PORTS = {"web": 8088, "control": 8088, "communication": 8090, "pg": 5432}


def listeners(settings, targets):
    for target in targets:
        if target in settings["WORKERS"]:
            yield target, int(settings["WORKERS"][target]["port"])
        elif target == "edge":
            for key in ("PUBLIC_URL", "CONTROL_URL"):
                url = urlsplit(settings[key])
                yield target, url.port or (443 if url.scheme == "https" else 80)
        else:
            key = "IM_ENDPOINT" if target == "communication" else target.upper() + "_ENDPOINT"
            yield target, int(settings[key].rsplit(":", 1)[1])


def check_bind(target, port, family, published_hosts, owned_sockets, kernel_rows):
    wildcard = "0.0.0.0" if family == socket.AF_INET else "::"
    published = set()
    for host in published_hosts:
        host = host or "0.0.0.0"
        if (":" in host) == (family == socket.AF_INET6):
            packed = socket.inet_pton(family, host)
            published.add("".join(f"{word:08X}" for (word,) in struct.iter_unpack("=I", packed)))

    # Check other interfaces even when the old container owns a specific IP.
    # Docker can also publish via NAT without a listening docker-proxy.
    in_use = bool(published)
    for row in kernel_rows:
        address, hex_port = row[1].split(":")
        if row[3] != "0A" or int(hex_port, 16) != port:
            continue
        if address not in published and row[9] not in owned_sockets:
            raise ValueError(f"{target} cannot bind port {port}: another interface is listening")
        in_use = True
    if in_use:
        return
    try:
        with socket.socket(family) as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if family == socket.AF_INET6:
                probe.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            probe.bind((wildcard, port))
            probe.listen(1)
    except OSError as exc:
        if family == socket.AF_INET6 and exc.errno in {errno.EAFNOSUPPORT, errno.EADDRNOTAVAIL}:
            return
        raise ValueError(f"{target} cannot bind {wildcard}:{port}: {exc}") from exc


def check_ports(bindings, project, containers, owned_sockets, kernel_tcp, kernel_tcp6=None):
    for target, port in bindings:
        published_hosts = set()
        host_sockets = set()
        container_port = CONTAINER_PORTS.get(target, port)
        for cid, owner, service, oneoff, network, ports in containers:
            own = (owner, service, oneoff) == (project, target, "False")
            # An upgrade may still find a pre-bridge Edge or Worker.
            if own and network == "host" and target not in CONTAINER_PORTS:
                host_sockets.update(owned_sockets.get(cid, ()))
            for destination, entries in (json.loads(ports) or {}).items():
                if not destination.endswith("/tcp"):
                    continue
                for entry in entries or ():
                    if int(entry["HostPort"]) != port:
                        continue
                    if not own or destination != f"{container_port}/tcp":
                        raise ValueError(f"{target} port {port} is published by container {cid}")
                    published_hosts.add(entry["HostIp"])
        check_bind(target, port, socket.AF_INET, published_hosts, host_sockets, kernel_tcp)
        if kernel_tcp6 is not None:
            check_bind(target, port, socket.AF_INET6, published_hosts, host_sockets, kernel_tcp6)


def host_ports(settings, targets, local_roles):
    assigned = {}
    for target, port in listeners(settings, local_roles):
        if port in assigned:
            raise ValueError(f"{target} and {assigned[port]} both publish port {port} on this host")
        assigned[port] = target
    containers = []
    owned_sockets = {}
    for line in sys.stdin:
        fields = line.rstrip("\n").split("\t")
        if fields[0] == "socket":
            owned_sockets.setdefault(fields[1], set()).add(fields[2])
        else:
            containers.append(fields)
    rows = [line.split() for line in Path("/proc/net/tcp").read_text().splitlines()[1:]]
    tcp6 = Path("/proc/net/tcp6")
    rows6 = [line.split() for line in tcp6.read_text().splitlines()[1:]] if tcp6.exists() else None
    check_ports(
        listeners(settings, targets),
        "moss-" + settings["SITE_ID"],
        containers,
        owned_sockets,
        rows,
        rows6,
    )


def business_url():
    if os.getenv("MOSSWORK_DATABASE_URL_FILE"):
        from octop.config import database_url_from_env

        return database_url_from_env()
    return os.environ["MOSSWORK_DATABASE_URL"]


def database():
    import psycopg

    return psycopg.connect(
        business_url(),
        connect_timeout=5,
        options="-c default_transaction_read_only=on -c statement_timeout=5000",
    )


def probe(label, target, operation):
    try:
        operation()
    except Exception as exc:
        # Driver exception text may include connection parameters.
        raise SystemExit(
            f"{label} -> {target} failed ({type(exc).__name__}: {exc})"
            if not label.endswith("PG_ENDPOINT")
            else f"{label} -> {target} failed ({type(exc).__name__})"
        ) from None
    print(f"{label} -> {target} OK", file=sys.stderr)


def connections(role, workers):
    import httpx

    def pg():
        with database() as db:
            db.execute("SELECT 1").fetchone()

    db_url = urlsplit(business_url())
    probe(role + " PG_ENDPOINT", f"{db_url.hostname}:{db_url.port or 5432}", pg)
    with httpx.Client(trust_env=False, follow_redirects=False, timeout=5) as client:

        def health(url):
            response = client.get(url)
            if response.status_code != 200:
                raise ValueError(f"HTTP {response.status_code}")

        im = os.environ["MOSSWORK_IM_URL"] + "/healthz"
        probe(role + " IM_ENDPOINT", im, lambda: health(im))
        if role == "web":
            control = os.environ["MOSSWORK_CONTROL_URL"] + "/api/health/ready"
            probe("web CONTROL_ENDPOINT", control, lambda: health(control))
            for name, origin in workers.items():
                url = origin + "/api/health/ready"
                probe("web WORKERS." + name, url, lambda url=url: health(url))
            return

    # Match NodeChannel's pinned HTTP destination, Host header, CA and redirect policy.
    # A check request without a run/token reaches the authenticated read path, then
    # Control rejects it with 422 before touching a task or extending a lease.
    origin = os.environ["MOSSWORK_CONTROL_URL"]

    def control_route():
        from octop.infra.execution.node_channel import NodeChannel

        channel = NodeChannel(origin, role, "offline-check")
        context = ssl.create_default_context(cafile=os.getenv("MOSSWORK_CONTROL_CA_FILE"))
        with httpx.Client(
            verify=context, trust_env=False, follow_redirects=False, timeout=5
        ) as client:
            response = client.post(
                channel.url + "/check",
                json={"node": role, "incarnation": "offline-check"},
                headers={
                    **channel.host_header,
                    "Authorization": "Bearer " + channel.secret.read_text().strip(),
                },
            )
            if response.status_code != 422 or not isinstance(response.json().get("detail"), str):
                raise ValueError(f"unexpected Control response HTTP {response.status_code}")

    probe(role + " CONTROL_URL", origin, control_route)


def recovery(message, node, generation, compose):
    import shlex

    prefix = shlex.join(
        [
            "sudo",
            "docker",
            "compose",
            "-p",
            compose[0],
            "-f",
            compose[1],
            "run",
            "--rm",
            "--no-deps",
            "-T",
            node,
            "mosswork",
            "execution",
        ]
    )
    generation = shlex.quote(generation)
    raise ValueError(
        f"recovery_required: {message}\n"
        f"On the original worker host inspect: {prefix} nodes\n"
        f"Drain if running: {prefix} drain --node {node} --incarnation {generation}\n"
        "Wait for in-flight work; preserve the original worker and its sandbox/initializer "
        "containers and stop them in the maintenance window. Then verify Docker evidence:\n"
        f"{prefix} confirm-stop --node {node} --incarnation {generation}\n"
        f"To verify and resume on this host: sudo ./deploy.sh recover-worker --node {node} --incarnation {generation}\n"
        "Reconcile unknown operations by their original IDs."
    )


def worker_plan(node, boot, row, local, compose, *, first_boot=False):
    """Return the sole safe deployment action given a DB generation and its Docker identity."""
    if not row:
        if local:
            if (
                first_boot
                and local["State"]["Running"] is False
                and local["State"].get("Status") in {"exited", "created"}
                and local["Config"]["Labels"].get("org.mosswork.incarnation") == boot
            ):
                return "create"
            raise ValueError(
                "recovery_required: local worker exists without a registered generation; inspect the original database and container"
            )
        return "create"
    generation = row["incarnation"]
    old_boot = generation.split(":", 1)[0]
    next_boot = hashlib.sha256(("offline-recover:" + generation).encode()).hexdigest()[:32]
    if row["role"] != "worker" or row["quarantined"] or boot not in (old_boot, next_boot):
        recovery(
            "registered identity differs or node is quarantined; verify the original installation",
            node,
            generation,
            compose,
        )
    if local and local["Id"] == row["container_id"] and local["State"]["Running"]:
        if (
            row["state"] == "ready"
            and row["leased"]
            and boot == old_boot
            and generation.split(":")[1:2]
            == [hashlib.sha256(local["State"]["StartedAt"].encode()).hexdigest()[:16]]
            and local["Config"]["Labels"].get("org.mosswork.incarnation") == old_boot
            and local["State"].get("Health", {}).get("Status") == "healthy"
        ):
            return "running"
        recovery(
            "registered worker is running but not ready for this generation",
            node,
            generation,
            compose,
        )
    evidence = json.loads(row["evidence"] or "{}")
    if (
        row["state"] != "stopped"
        or evidence.get("source") != "docker.inspect"
        or evidence.get("container_id") != row["container_id"]
        or evidence.get("running") is not False
    ):
        recovery("missing verified stop evidence for this generation", node, generation, compose)
    if local:
        label = local["Config"]["Labels"].get("org.mosswork.incarnation")
        old = (
            local["Id"] == row["container_id"]
            and label == old_boot
            and local["State"]["FinishedAt"] == evidence.get("finished_at")
        )
        replacement = boot == next_boot and label == next_boot
        if local["State"]["Running"] or not (old or replacement):
            recovery(
                "local container differs from the proven stopped worker", node, generation, compose
            )
    elif boot != next_boot:
        recovery(
            "original container is missing; verify the original host and volumes",
            node,
            generation,
            compose,
        )
    return "replace " + next_boot


def worker_state(project, compose_file, expected_id, phase=""):
    import docker
    from psycopg.rows import dict_row

    node = os.environ["MOSSWORK_NODE_ID"]
    with database() as db, db.cursor(row_factory=dict_row) as cur:
        row = cur.execute(
            """SELECT n.*, n.lease_until > extract(epoch FROM now())::bigint AS leased,
                      s.evidence, EXISTS (SELECT 1 FROM settings WHERE key='execution.quarantine.' || n.node_id) AS quarantined
               FROM execution_nodes n LEFT JOIN execution_stops s USING (node_id, incarnation)
               WHERE n.node_id=%s""",
            (node,),
        ).fetchone()
        first_boot = False
        if not row and expected_id and phase == "first":
            admission = cur.execute(
                """SELECT EXISTS (SELECT 1 FROM settings WHERE key='execution.enrollment.' || %s)
                   AND NOT EXISTS (SELECT 1 FROM execution_placements WHERE node_id=%s)
                   AND NOT EXISTS (SELECT 1 FROM execution_stops WHERE node_id=%s)
                   AND NOT EXISTS (SELECT 1 FROM settings WHERE key='execution.quarantine.' || %s)
                   AS first_boot""",
                (node, node, node, node),
            ).fetchone()
            first_boot = admission["first_boot"]
        volumes = cur.execute(
            """SELECT p.agent_id,p.volume_name FROM execution_placements p WHERE p.node_id=%s
               AND p.volume_name IS NOT NULL AND (EXISTS (SELECT 1 FROM settings s WHERE s.key IN
               ('execution.volume.' || p.instance_id, 'execution.legacy.' || p.instance_id)) OR EXISTS
               (SELECT 1 FROM execution_workspace_recoveries r WHERE r.instance_id=p.instance_id))""",
            (node,),
        ).fetchall()
    client = docker.from_env(timeout=5)
    try:
        for volume in volumes:
            details = client.api.inspect_volume(volume["volume_name"])
            if (details.get("Labels") or {}).get("mosswork.agent.id") != volume[
                "agent_id"
            ] or details.get("Options"):
                raise ValueError(
                    f"Restore original workspace volume {volume['volume_name']} for {node}"
                )
        try:
            local = client.api.inspect_container(os.environ["MOSSWORK_CONTAINER_ID"])
        except docker.errors.NotFound:
            local = None
        if local:
            labels = local["Config"]["Labels"]
            if (
                local["Id"] != expected_id
                or labels.get("org.mosswork.node") != node
                or labels.get("com.docker.compose.project") != project
                or labels.get("com.docker.compose.service") != node
                or labels.get("com.docker.compose.oneoff") != "False"
            ):
                raise ValueError(
                    f"Worker container name collision for {node}; verify name and ownership labels"
                )
        elif expected_id:
            raise ValueError(f"Missing original named worker container for {node}")
        print(
            worker_plan(
                node,
                os.environ["MOSSWORK_NODE_INCARNATION"],
                row,
                local,
                (project, compose_file),
                first_boot=first_boot,
            )
        )
    finally:
        client.close()


if __name__ == "__main__":
    if sys.argv[1] == "connections":
        connections(sys.argv[2], json.loads(sys.argv[3]))
    elif sys.argv[1] == "worker-state":
        worker_state(*sys.argv[2:])
    else:
        raise SystemExit("Unknown probe")
