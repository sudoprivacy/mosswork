"""Rendezvous for a multi-role offline upgrade. Only Control bridges the two databases."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from contextlib import ExitStack
from pathlib import Path
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

STAGES = (
    "joined",
    "drained",
    "stopped",
    "files",
    "backup",
    "database",
    "migrated",
    "control",
    "online",
    "healthy",
    "published",
)
WAITING = 75
POLL = 2.0


def database_url(key: str) -> str:
    value = os.getenv(key)
    path = os.getenv(key + "_FILE")
    if value and path:
        raise ValueError(f"set only one of {key} and {key}_FILE")
    if path:
        value = Path(path).read_text(encoding="utf-8").strip()
    if not value:
        raise ValueError(f"missing {key} or {key}_FILE")
    return value


def legacy_external_pg(app: Any, im: Any) -> bool:
    """Match a pair provisioned by external_pg.py, never infer it from absent hosts."""
    targets = [("mosswork", "mosswork_app"), ("mosswork_im", "im_app")]
    connections = (app, im)
    actual = [
        conn.execute("SELECT current_database(), current_user").fetchone() for conn in connections
    ]
    if not any(
        name in {"mosswork", "mosswork_im"} or role in {"mosswork_app", "im_app"}
        for name, role in actual
    ):
        # Non-standard databases have no legacy exemption. Retain the managed PG backup.
        return False
    failure = (
        "Cannot verify issued PostgreSQL ownership. Check both database URLs, "
        "original bootstrap.sql grants and the mosswork_bootstrap role with the DBA."
    )
    if actual != targets:
        raise ValueError(failure)
    signatures = []
    for conn in connections:
        signature = conn.execute("""
            SELECT pg_postmaster_start_time(),inet_server_addr(),inet_server_port(),
                   EXISTS (SELECT FROM pg_roles WHERE rolname='mosswork_bootstrap'),
                   to_regclass('public.mosswork_offline_binding') IS NOT NULL
        """).fetchone()
        signatures.append(signature)
    if signatures[0] != signatures[1] or signatures[0][4]:
        raise ValueError(failure)
    if signatures[0][3]:
        return False
    for conn in connections:
        databases = conn.execute("""
            SELECT datname,pg_get_userbyid(datdba) FROM pg_database d
            WHERE datname IN ('mosswork','mosswork_im') AND datallowconn
              AND NOT EXISTS (
                SELECT FROM aclexplode(COALESCE(d.datacl,acldefault('d',d.datdba))) a
                WHERE a.grantee=0
              ) ORDER BY datname
        """).fetchall()
        secure = conn.execute("""
            SELECT current_schema()='public'
              AND current_setting('transaction_read_only')='off'
              AND has_schema_privilege(current_user,'public','USAGE')
              AND has_schema_privilege(current_user,'public','CREATE')
              AND NOT EXISTS (
                SELECT FROM pg_namespace n,
                  aclexplode(COALESCE(n.nspacl,acldefault('n',n.nspowner))) a
                WHERE n.nspname='public' AND a.grantee=0
              )
              AND NOT EXISTS (
                SELECT FROM pg_class WHERE relnamespace='public'::regnamespace
                AND relkind IN ('r','p','S','v','m') AND NOT pg_has_role(relowner,'USAGE')
              )
              AND EXISTS (
                SELECT FROM pg_database d,
                  aclexplode(COALESCE(d.datacl,acldefault('d',d.datdba))) a
                WHERE d.datname='postgres' AND a.grantee=0 AND a.privilege_type='CONNECT'
              )
        """).fetchone()[0]
        if databases != targets or not secure:
            raise ValueError(failure)
    return True


def inspect_database(conn: Any, business: bool, spec: dict[str, Any]) -> None:
    site, im, binding = conn.execute(
        "SELECT to_regclass('public.offline_site'), to_regclass('public.schema_migrations'), "
        "to_regclass('public.mosswork_offline_binding')"
    ).fetchone()
    if business:
        if not site or conn.execute("SELECT identity FROM public.offline_site").fetchall() != [
            (spec["site"],)
        ]:
            raise ValueError("wrong business database or site identity")
        row = conn.execute(
            "SELECT value FROM public.settings WHERE key='execution.workers'"
        ).fetchone()
        if not row or sorted(json.loads(row[0])) != spec["workers"]:
            raise ValueError("configured Worker topology differs from the business database")
    elif (
        site
        or not im
        or not conn.execute("SELECT 1 FROM public.schema_migrations LIMIT 1").fetchone()
    ):
        raise ValueError("expected an initialized communication database")
    if fingerprint := os.getenv("MOSSWORK_OFFLINE_PG_FINGERPRINT"):
        purpose = "business" if business else "communication"
        if not binding or conn.execute(
            "SELECT fingerprint,purpose FROM public.mosswork_offline_binding"
        ).fetchall() != [(fingerprint, purpose)]:
            raise ValueError(f"wrong {purpose} database binding")


class Upgrade:
    def __init__(self, args: argparse.Namespace):
        workers = args.workers.split(",")
        reserved = {"edge", "web", "pg", "control", "communication"}
        if (
            not all(re.fullmatch("[a-z][a-z0-9-]{0,47}", w) for w in [*workers, args.site])
            or len(set(workers)) != len(workers)
            or set(workers) & reserved
            or not re.fullmatch("[a-f0-9]{64}", args.bundle)
            or not args.source
            or not args.batch
        ):
            raise ValueError("invalid site, worker list or release identity")
        expected = {"web", "control", *workers}
        if args.pg_mode == "issued":
            expected.add("pg")
        roles = set(args.roles.split(",")) - {"edge"}
        if roles - expected - {"communication"}:
            raise ValueError("unexpected role for this topology")
        self.expected = expected | {"communication"}
        self.control = "control" in roles
        self.phase = STAGES.index(args.stage) + 1
        self.batch = args.batch
        self.spec = {
            "site": args.site,
            "workers": sorted(workers),
            "mode": args.pg_mode,
            "source": args.source,
            "bundle": args.bundle,
        }
        self.members: dict[bool, set[str]] = {}
        if roles & expected:
            self.members[True] = roles & expected
        if self.control or "communication" in roles:
            self.members[False] = roles & {"communication"}

    def _arrive(self, conn: Any, business: bool) -> tuple[int, dict[str, int], list[str]] | None:
        conn.execute("SET LOCAL lock_timeout='5s'")
        if self.phase == 1:
            inspect_database(conn, business, self.spec)
        conn.execute("SELECT pg_advisory_xact_lock(1719071022)")
        exists = conn.execute("SELECT to_regclass('public.moss_offline_upgrade_sync')").fetchone()[
            0
        ]
        if not exists:
            if self.phase != 1:
                raise ValueError("missing upgrade batch, resume from joined")
            if not self.control:
                return None
            conn.execute("""CREATE TABLE public.moss_offline_upgrade_sync (
                seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                batch text NOT NULL UNIQUE, spec jsonb NOT NULL,
                released integer NOT NULL DEFAULT 0,
                arrivals jsonb NOT NULL DEFAULT '{}', waiting jsonb NOT NULL DEFAULT '[]'
            )""")
        row = conn.execute(
            "SELECT batch,spec,released,arrivals,waiting FROM public.moss_offline_upgrade_sync "
            "ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        if row and row[1]["site"] != self.spec["site"]:
            raise ValueError("database belongs to another site")
        if not row or row[0] != self.batch:
            if self.phase != 1 or (row and row[2] < len(STAGES)):
                raise ValueError("another upgrade batch is active, resume the original backup ID")
            if not self.control:
                return None
            conn.execute(
                "INSERT INTO public.moss_offline_upgrade_sync(batch,spec) VALUES(%s,%s)",
                (self.batch, Jsonb(self.spec)),
            )
            released, arrivals, waiting = 0, {}, []
        else:
            _, spec, released, arrivals, waiting = row
            if spec != self.spec:
                raise ValueError("upgrade site, bundle, source or topology mismatch")
        if released + 1 < self.phase:
            raise ValueError(f"resume the previous upgrade stage {STAGES[released]}")
        if released < self.phase:
            new = {
                role: self.phase
                for role in self.members[business]
                if arrivals.get(role, 0) < self.phase
            }
            if new:
                arrivals.update(new)
                conn.execute(
                    "UPDATE public.moss_offline_upgrade_sync SET arrivals=%s WHERE batch=%s",
                    (Jsonb(arrivals), self.batch),
                )
        return released, arrivals, waiting

    def poll(self) -> list[str]:
        # Lock in business -> communication order. Hold neither lock while sleeping.
        # If a restart interrupts the second commit, replay the missing release only.
        with ExitStack() as stack:
            state = {}
            arrivals: dict[str, int] = {}
            for business in self.members:
                key = "MOSSWORK_DATABASE_URL" if business else "MOSSWORK_IM_DATABASE_URL"
                conn = stack.enter_context(psycopg.connect(database_url(key), connect_timeout=5))
                result = self._arrive(conn, business)
                if result is None:
                    return ["control"]
                released, local, waiting = result
                state[conn] = (released, waiting)
                arrivals.update(local)
            if not self.control:
                for released, waiting in state.values():
                    if released < self.phase:
                        return sorted(r for r in waiting if arrivals.get(r, 0) < self.phase) or [
                            "control"
                        ]
                return []
            expected = self.expected
            if self.spec["mode"] == "issued":
                app, im = state
                if legacy_external_pg(app, im):
                    if "pg" in arrivals:
                        raise ValueError("unexpected managed pg host for external PostgreSQL")
                    expected = expected - {"pg"}
            missing = sorted(r for r in expected if arrivals.get(r, 0) < self.phase)
            for conn, (released, waiting) in state.items():
                if released < self.phase and (not missing or waiting != missing):
                    conn.execute(
                        "UPDATE public.moss_offline_upgrade_sync SET released=%s,waiting=%s "
                        "WHERE batch=%s",
                        (released if missing else self.phase, Jsonb(missing), self.batch),
                    )
            return missing


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=STAGES)
    for key in ("site", "batch", "bundle", "source", "roles", "workers"):
        parser.add_argument("--" + key, required=True)
    parser.add_argument("--pg-mode", required=True, choices=("issued", "customer"))
    parser.add_argument("--timeout", type=int, default=3600)
    args = parser.parse_args(argv)
    upgrade = Upgrade(args)
    deadline = time.monotonic() + args.timeout
    previous = ""
    while True:
        try:
            waiting = upgrade.poll()
            if not waiting:
                print(f"{args.stage}: ready", flush=True)
                return 0
            message = f"{args.stage}: waiting for {', '.join(waiting)}"
        except psycopg.OperationalError as exc:
            message = f"{args.stage}: waiting for PostgreSQL ({type(exc).__name__})"
        if message != previous:
            print(message, flush=True)
            previous = message
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return WAITING
        time.sleep(min(POLL, remaining))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except ValueError as error:
        raise SystemExit(str(error)) from None
    except (psycopg.Error, OSError) as error:
        raise SystemExit(f"Upgrade synchronization failed ({type(error).__name__})") from None
