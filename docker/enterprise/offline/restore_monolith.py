"""Adopt a frozen release-monolith backup into a newly provisioned PostgreSQL site."""

import argparse
import hashlib
import json
import os
from pathlib import Path

import psycopg

from octop.config import database_url_from_env
from octop.infra.backend.isolation import workspace_volume_name
from octop.infra.db.factory import require_business_binding
from octop.infra.execution.roles import initialize
from octop.infra.execution.shards import worker_topology
from octop.infra.utils.paths import PathLayout


def require(condition, message):
    if not condition:
        raise ValueError(message)


def volumes(path, agents, home):
    """Match Docker's inspected volumes to the immutable identity in the restored DB."""
    expected = {
        workspace_volume_name(home / "agents" / name, f"{pk}:{owner}"): name
        for pk, name, owner in agents
    }
    names = set(expected.values())
    result = {}
    inventory = json.loads(path.read_bytes())
    require(isinstance(inventory, list), "Expected a docker volume inspect array")
    for item in inventory:
        name = item["Name"]
        agent = (item.get("Labels") or {}).get("mosswork.agent.id")
        if name not in expected and agent not in names:
            continue
        require(
            name in expected
            and agent == expected[name]
            and agent not in result
            and item["Driver"] == "local"
            and not item.get("Options"),
            f"Unexpected, duplicate or unsupported workspace volume: {name}",
        )
        result[agent] = name
    return result


def prepare(conn, site):
    tables = {
        row[0] for row in conn.execute("SELECT tablename FROM pg_tables WHERE schemaname='public'")
    }
    if os.environ.get("MOSSWORK_OFFLINE_PG_FINGERPRINT"):
        tables.discard("mosswork_offline_binding")
    if "offline_monolith_restore" in tables:
        row = conn.execute("SELECT site,complete FROM offline_monolith_restore").fetchone()
        require(row == (site, False), "Target already adopted or belongs to a different site")
        return
    require(not tables, "Prepare a new empty target database before restoring the backup")
    with conn.transaction():
        conn.execute(
            "CREATE TABLE offline_monolith_restore (id int PRIMARY KEY CHECK(id=1), "
            "site text NOT NULL, inventory text, complete boolean NOT NULL DEFAULT false)"
        )
        conn.execute("INSERT INTO offline_monolith_restore(id,site) VALUES (1,%s)", (site,))


def finish(conn, site, node, source_file, target_file):
    # This marker can only be created before pg_restore, while the target DB is empty.
    row = conn.execute(
        "SELECT site,inventory,complete FROM offline_monolith_restore WHERE id=1"
    ).fetchone()
    require(row and row[0] == site, "Prepare the isolated target before restoring the backup")
    if row[2]:
        print("Restore has already completed on this site")
        return
    require(node in worker_topology(), "Unknown target Worker")
    require(
        conn.execute("SELECT 1 FROM users WHERE role='admin' LIMIT 1").fetchone(),
        "Missing administrator in restored user database",
    )
    require(
        not conn.execute("SELECT to_regclass('public.offline_site')").fetchone()[0],
        "An existing offline site must use its own upgrade procedure",
    )
    if row[1] is None:
        mode = conn.execute("SELECT value FROM settings WHERE key='execution.mode'").fetchone()
        require(mode != ("distributed-v1",), "Distributed sites must use their own stop proofs")
    paths = PathLayout.from_env()
    agents = conn.execute("SELECT id,agent_id,user_id FROM agents ORDER BY id").fetchall()
    source = volumes(source_file, agents, paths.root)
    target = volumes(target_file, agents, paths.root)
    require(source == target, "Restored workspace inventory differs from the source")
    manifest = json.dumps([node, agents, source], sort_keys=True)
    digest = hashlib.sha256(manifest.encode()).hexdigest()
    require(row[1] in (None, digest), "Resume with the same backup, Worker and restored volumes")
    for table in ("execution_nodes", "execution_placements"):
        if conn.execute("SELECT to_regclass(%s)", ("public." + table,)).fetchone()[0]:
            require(not conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone(), "Target in use")
    if conn.execute("SELECT to_regclass('public.execution_runs')").fetchone()[0]:
        require(
            not conn.execute(
                "SELECT 1 FROM execution_runs WHERE state NOT IN ('completed','cancelled','failed') LIMIT 1"
            ).fetchone(),
            "Resolve all outstanding executions before taking the source backup",
        )
    conn.execute("UPDATE offline_monolith_restore SET inventory=%s WHERE id=1", (digest,))
    initialize(paths.root)
    with conn.transaction():
        for pk, agent, owner in agents:
            volume = source.get(agent)
            conn.execute(
                "INSERT INTO execution_placements "
                "(agent_id,instance_id,user_id,node_id,version,state,volume_name) "
                "VALUES (%s,%s,%s,%s,1,'active',%s)",
                (agent, pk, owner or 0, node, volume),
            )
            if volume:
                conn.execute(
                    "INSERT INTO settings(key,value) VALUES (%s,%s)",
                    (f"execution.volume.{pk}", volume),
                )
        conn.execute(
            "CREATE TABLE offline_site (singleton int PRIMARY KEY CHECK(singleton=1), identity text NOT NULL)"
        )
        conn.execute("INSERT INTO offline_site VALUES (1,%s)", (site,))
        conn.execute("UPDATE offline_monolith_restore SET complete=true WHERE id=1")
    print(f"Adopted {len(agents)} agents and {len(source)} restored workspace volumes on {node}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("prepare")
    adopt = actions.add_parser("finish")
    adopt.add_argument("--node", required=True)
    adopt.add_argument("--source-volumes", required=True, type=Path)
    adopt.add_argument("--restored-volumes", required=True, type=Path)
    args = parser.parse_args()
    site = os.environ["MOSSWORK_OFFLINE_SITE"]
    with psycopg.connect(database_url_from_env(), autocommit=True) as conn:
        if fingerprint := os.environ.get("MOSSWORK_OFFLINE_PG_FINGERPRINT"):
            require_business_binding(conn, fingerprint)
        conn.execute("SELECT pg_advisory_lock(1719071021)")
        if args.action == "prepare":
            prepare(conn, site)
        else:
            finish(conn, site, args.node, args.source_volumes, args.restored_volumes)


if __name__ == "__main__":
    main()
