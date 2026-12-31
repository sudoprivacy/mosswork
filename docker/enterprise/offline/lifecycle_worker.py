"""Run inside a one-off container with the installed worker's DB and local Docker socket."""

import hashlib
import json
import os
import re
import subprocess
import sys
import time
from contextlib import closing


def business_url():
    if os.getenv("MOSSWORK_DATABASE_URL_FILE"):
        from octop.config import database_url_from_env

        return database_url_from_env()
    return os.environ["MOSSWORK_DATABASE_URL"]


def require(condition, message):
    if not condition:
        raise ValueError(message)


def children(client, node, generation, project):
    # This script runs in the previous release's image during an upgrade.
    # Keep stop evidence independent of the target release's Python helpers.
    result = client.containers.list(
        all=True,
        filters={
            "label": [
                "org.mosswork.node=" + node,
                "org.mosswork.incarnation=" + generation,
                "mosswork.agent.id",
            ]
        },
    )
    for child in result:
        labels = child.labels
        policy = labels.get("mosswork.isolation.policy", "")
        suffix = "_init" if labels.get("mosswork.sandbox.init") == "1" else ""
        volumes = [m for m in child.attrs.get("Mounts", []) if m.get("Type") == "volume"]
        require(
            labels.get("org.mosswork.node") == node
            and labels.get("org.mosswork.incarnation") == generation
            and labels.get("mosswork.agent.id")
            and re.fullmatch("[0-9a-f]{64}", policy)
            and child.name == f"mosswork_private_{policy[:24]}{suffix}"
            and len(volumes) == 1
            and re.fullmatch("mosswork_workspace_[0-9a-f]{24}", volumes[0].get("Name", ""))
            and labels.get("com.docker.compose.project") in (None, project),
            f"Unexpected sandbox ownership: {child.id}",
        )
        volume = client.volumes.get(volumes[0]["Name"]).attrs
        require(
            not volume.get("Options")
            and (volume.get("Labels") or {}).get("mosswork.agent.id")
            == labels["mosswork.agent.id"],
            f"Unexpected workspace ownership: {child.id}",
        )
    return result


def identity(worker, node, generation, project, expected):
    labels = worker.labels
    state = worker.attrs["State"]
    match = re.fullmatch(r"([0-9a-f]{32}):([0-9a-f]{16}):([0-9a-f]{32})", generation)
    require(
        match
        and worker.id == expected
        and worker.name == f"{project}-{node}"
        and labels.get("com.docker.compose.project") == project
        and labels.get("com.docker.compose.service") == node
        and labels.get("com.docker.compose.oneoff") == "False"
        and labels.get("org.mosswork.node") == node
        and labels.get("org.mosswork.incarnation") == match[1]
        and hashlib.sha256(state["StartedAt"].encode()).hexdigest()[:16] == match[2],
        f"Worker {node}: registered generation differs from the original container",
    )
    return [worker.id, generation, state["StartedAt"], state["FinishedAt"]]


def execution(operation, node, generation):
    subprocess.run(
        ["mosswork", "execution", operation, "--node", node, "--incarnation", generation],
        check=True,
        stdout=sys.stderr,
    )


def node_row(db, node):
    row = db.execute(
        "SELECT container_id, incarnation, state FROM execution_nodes "
        "WHERE node_id=%s AND role='worker'",
        (node,),
    ).fetchone()
    require(row, f"Worker {node}: missing registered generation")
    return row


def wait_drained(db, node, expected, generation, running, timeout):
    deadline = time.monotonic() + timeout
    previous = None
    while True:
        container_id, current, state = node_row(db, node)
        require(
            (container_id, current) == (expected, generation)
            and (not running or state == "draining"),
            f"Worker {node}: generation or drain state changed",
        )
        tasks = db.execute(
            "SELECT run_id, state FROM execution_runs WHERE node_id=%s AND incarnation=%s "
            "AND state IN ('running','cancel_requested','awaiting_approval','unknown') "
            "ORDER BY run_id",
            (node, generation),
        ).fetchall()
        if tasks != previous:
            for run, status in tasks:
                print(f"{node} {generation} {status} {run}", file=sys.stderr, flush=True)
            previous = tasks
        # Unknown outcomes need reconciliation after stop proof. They cannot execute.
        if all(status == "unknown" for _, status in tasks):
            return
        require(
            running and time.monotonic() < deadline,
            f"Worker {node} still has in-flight work. Inspect the run IDs above and retry.",
        )
        time.sleep(min(2, max(0, deadline - time.monotonic())))


def stop_worker(client, connect, node, project, expected, receipt, timeout):
    worker = client.containers.get(expected)
    running = worker.attrs["State"]["Running"]
    if not running and receipt:
        saved = json.loads(receipt)
        if (
            saved[0] == worker.id
            and saved == identity(worker, node, saved[1], project, expected)
            and not any(
                child.status not in ("exited", "created", "dead")
                for child in children(client, node, saved[1], project)
            )
        ):
            return saved  # A previous confirm-stop succeeded, even if the local PG is now down.
    with connect() as db:
        registered, generation, _ = node_row(db, node)
        require(registered == expected, f"Worker {node}: database container ID differs")
        identity(worker, node, generation, project, expected)
        print(f"Worker {node} {generation}", file=sys.stderr, flush=True)
        if running:
            execution("drain", node, generation)
        wait_drained(db, node, expected, generation, running, timeout)

    # First check ownership, then stop the parent. Discover children again after
    # the parent exits to include an initializer created just before shutdown.
    children(client, node, generation, project)
    if running:
        worker.stop(timeout=60)
    for child in children(client, node, generation, project):
        if child.status not in ("exited", "created", "dead"):
            child.stop(timeout=60)
    execution("confirm-stop", node, generation)
    worker.reload()
    require(not worker.attrs["State"]["Running"], f"Worker {node} restarted during stop")
    return identity(worker, node, generation, project, expected)


def main():
    import docker
    import psycopg

    def connect():
        return psycopg.connect(
            business_url(),
            autocommit=True,
            connect_timeout=5,
            options="-c default_transaction_read_only=on -c statement_timeout=5000",
        )

    project, expected, receipt, timeout = sys.argv[1:]
    with closing(docker.from_env(timeout=75)) as client:
        print(
            json.dumps(
                stop_worker(
                    client,
                    connect,
                    os.environ["MOSSWORK_NODE_ID"],
                    project,
                    expected,
                    receipt,
                    int(timeout),
                )
            )
        )


if __name__ == "__main__":
    main()
