"""Verify both external databases together before allowing either schema migration."""

import argparse
import os
from contextlib import ExitStack
from pathlib import Path

import psycopg


class DatabaseCheckError(ValueError):
    pass


def managed_instance(conn, site, purpose):
    managed = conn.execute("SELECT to_regnamespace('mosswork_internal') IS NOT NULL").fetchone()[0]
    if not managed:
        return None
    rows = conn.execute("SELECT site, purpose, instance FROM mosswork_internal.instance").fetchall()
    if len(rows) != 1 or rows[0][:2] != (site, purpose) or not rows[0][2]:
        raise DatabaseCheckError(
            f"{purpose}: PostgreSQL instance belongs to another site or purpose"
        )
    return rows[0][2]


def inspect(conn, purpose, fingerprint, bound):
    # This lock is scoped to a database. Two aliases for one database conflict even
    # through a proxy; competing installers must retry after the first transaction.
    locked, schema, writable, ddl = conn.execute(
        """SELECT pg_try_advisory_xact_lock(724008), current_schema(),
                  current_setting('transaction_read_only') = 'off',
                  has_schema_privilege(current_user, 'public', 'USAGE')
                  AND has_schema_privilege(current_user, 'public', 'CREATE')"""
    ).fetchone()
    if not locked:
        raise DatabaseCheckError(
            f"{purpose}: same database assigned twice or another installer is active"
        )
    if schema != "public" or not writable or not ddl:
        raise DatabaseCheckError(
            f"{purpose}: require a writable public schema with USAGE and CREATE"
        )
    marked = conn.execute("SELECT to_regclass('public.mosswork_offline_binding')").fetchone()[0]
    if marked:
        rows = conn.execute(
            "SELECT fingerprint, purpose FROM public.mosswork_offline_binding"
        ).fetchall()
        if rows != [(fingerprint, purpose)]:
            raise DatabaseCheckError(f"{purpose}: database belongs to another site or purpose")
        if conn.execute(
            """SELECT EXISTS (SELECT FROM pg_class WHERE relnamespace='public'::regnamespace
                 AND relkind IN ('r','p','S','v','m') AND NOT pg_has_role(relowner, 'USAGE'))"""
        ).fetchone()[0]:
            raise DatabaseCheckError(
                f"{purpose}: migration account must own the existing schema objects"
            )
        return True
    if bound:
        raise DatabaseCheckError(
            f"{purpose}: missing binding from the original database; restore the site backup"
        )
    occupied = conn.execute(
        """SELECT EXISTS (SELECT FROM pg_class WHERE relnamespace='public'::regnamespace)
               OR EXISTS (SELECT FROM pg_proc WHERE pronamespace='public'::regnamespace)
               OR EXISTS (SELECT FROM pg_type WHERE typnamespace='public'::regnamespace)"""
    ).fetchone()[0]
    if occupied:
        raise DatabaseCheckError(
            f"{purpose}: expected an empty public schema or this site's original database"
        )
    return False


def check_databases(urls, fingerprint, *, bind, bound, site=None):
    pending = []
    instances = set()
    with ExitStack() as stack:
        for purpose, url in urls.items():
            try:
                conn = stack.enter_context(psycopg.connect(url, connect_timeout=5))
                if site:
                    if conn.pgconn.ssl_in_use:
                        raise DatabaseCheckError(
                            f"{purpose}: expected a non-SSL database connection"
                        )
                    instances.add(managed_instance(conn, site, purpose))
                    if not conn.execute("SELECT pg_try_advisory_lock(724009)").fetchone()[0]:
                        raise DatabaseCheckError(f"{purpose}: database installer lock unavailable")
                if not inspect(conn, purpose, fingerprint, bound):
                    pending.append((purpose, conn))
            except psycopg.Error as exc:
                # A driver error may contain the password or the original URI.
                raise DatabaseCheckError(
                    f"{purpose}: PostgreSQL connection or schema check failed ({type(exc).__name__})"
                ) from None
        if len(instances) > 1:
            raise DatabaseCheckError("业务库与通信库的内置 PostgreSQL 实例不一致")
        if bind:
            for purpose, conn in pending:
                conn.execute(
                    """CREATE TABLE public.mosswork_offline_binding (
                        singleton boolean PRIMARY KEY CHECK (singleton),
                        fingerprint text NOT NULL, purpose text NOT NULL)"""
                )
                conn.execute(
                    "INSERT INTO public.mosswork_offline_binding VALUES (true, %s, %s)",
                    (fingerprint, purpose),
                )
    # A failure committing the second DB can leave one matching binding. A retry
    # verifies it and binds the remaining empty database under the same identity.


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--check", action="store_true")
    action.add_argument("--bind", action="store_true")
    parser.add_argument("--bound", action="store_true")
    args = parser.parse_args()
    customer = bool(os.environ.get("MOSSWORK_OFFLINE_PG_FINGERPRINT"))
    urls = {
        purpose: Path(os.environ[var + "_FILE"]).read_text().strip()
        if customer
        else os.environ[var]
        for purpose, var in (
            ("business", "MOSSWORK_DATABASE_URL"),
            ("communication", "MOSSWORK_IM_DATABASE_URL"),
        )
    }
    try:
        if customer:
            check_databases(
                urls,
                os.environ["MOSSWORK_OFFLINE_PG_FINGERPRINT"],
                bind=args.bind,
                bound=args.bound,
                site=os.environ.get("MOSSWORK_OFFLINE_SITE"),
            )
        else:
            for purpose, url in urls.items():
                try:
                    with psycopg.connect(url, connect_timeout=5) as conn:
                        conn.execute("SELECT 1").fetchone()
                except psycopg.Error as exc:
                    raise DatabaseCheckError(
                        f"{purpose}: database connection failed ({type(exc).__name__})"
                    ) from None
    except DatabaseCheckError as exc:
        raise SystemExit(str(exc)) from None
    except psycopg.Error as exc:
        raise SystemExit(f"Failed to record database binding ({type(exc).__name__})") from None
    print("PostgreSQL business and communication databases verified")
