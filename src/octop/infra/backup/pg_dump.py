"""PostgreSQL dump/restore via client tools on PATH."""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from collections.abc import Sequence
from pathlib import Path

import psycopg

from octop.infra.db.migrate import _discover
from octop.infra.db.pool import DatabasePool
from octop.infra.errors import ErrorCode, MossworkError


def _require_tool(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise MossworkError(
            ErrorCode.INTERNAL_ERROR,
            f"{name} not found on PATH; required for PostgreSQL backup/restore",
        )
    return path


def memory_schemas(pool: DatabasePool) -> tuple[str, ...]:
    """The PG memory store also keeps raw turns in pre-migration agent schemas."""
    with pool.connect() as conn:
        rows = conn.execute(
            "SELECT table_schema FROM information_schema.tables WHERE table_name='raw_events' "
            "AND table_schema ~ '^agent_[a-z0-9_]+$'"
        ).fetchall()
    legacy = {str(row[0]) for row in rows}
    # A legacy namespace can be renamed during first access before pg_dump starts.
    archived = {name[:56] + "__old" for name in legacy if not name.endswith("__old")}
    return ("moss_memory", *sorted(legacy | archived))


def dump_postgres(
    conninfo: str,
    dest: Path,
    *,
    exclude_table_data: Sequence[str] = (),
) -> None:
    pg_dump = _require_tool("pg_dump")
    dest.parent.mkdir(parents=True, exist_ok=True)
    cmd = [pg_dump, "-Fc", "-f", str(dest), "--dbname", conninfo]
    for table in exclude_table_data:
        cmd.extend(["--exclude-table-data", table])
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise MossworkError(
            ErrorCode.INTERNAL_ERROR,
            f"pg_dump failed: {proc.stderr.strip() or proc.stdout.strip()}",
        )


def _preserve_memory(pg_restore: str, conninfo: str, dump_file: Path, toc: Path) -> list[str]:
    # A pre-fix archive may include conversation bodies despite includes_chats=false.
    listing = subprocess.run(
        [pg_restore, "--list", str(dump_file)], capture_output=True, text=True, check=False
    )
    if listing.returncode:
        raise MossworkError(
            ErrorCode.INTERNAL_ERROR, f"pg_restore failed: {listing.stderr.strip()}"
        )
    schemas = {
        "moss_memory",
        *re.findall(r"^\d+; \d+ \d+ TABLE (agent_[a-z0-9_]+) raw_events ", listing.stdout, re.M),
    }
    with psycopg.connect(conninfo) as conn:
        existing = {
            r[0]
            for r in conn.execute(
                "SELECT nspname FROM pg_namespace WHERE nspname=ANY(%s)", (list(schemas),)
            )
        }
        btree_gin = conn.execute("SELECT 1 FROM pg_extension WHERE extname='btree_gin'").fetchone()
    # -N skips objects inside a schema but pg_restore --clean still drops the
    # schema itself. Keep its schema entry, ACLs and installed extension intact.
    flags = [arg for ns in sorted(existing) for arg in ("--exclude-schema", ns)]
    keep: list[str] = []
    for line in listing.stdout.splitlines():
        entry = re.match(r"^\d+; \d+ \d+ (.*)$", line)
        if entry:
            desc = entry[1]
            data = re.match(r"(?:TABLE DATA|SEQUENCE SET) (\w+) ", desc)
            if data and data[1] in schemas:
                continue
            schema = re.match(
                r"(?:SCHEMA -|(?:COMMENT|ACL|SECURITY LABEL) - SCHEMA) (\w+)(?: |$)", desc
            )
            if schema and schema[1] in existing:
                continue
            if btree_gin and re.match(
                r"(?:EXTENSION -|(?:COMMENT|ACL) - EXTENSION) btree_gin(?: |$)", desc
            ):
                continue
        keep.append(line)
    toc.write_text("\n".join(keep) + "\n", encoding="utf-8")
    return [*flags, "--use-list", str(toc)]


def _restore_legacy(conninfo: str, script: Path, version: int) -> None:
    """Restore pre-v051 archives and replace the new dependent tables atomically."""
    migrations = dict(_discover("postgresql"))
    with psycopg.connect(conninfo, prepare_threshold=None) as conn, script.open("rb") as stream:
        # pg_restore --clean only knows tables listed in the archive. v051
        # added references to v048 knowledge tables that block its DROP commands.
        conn.execute(
            "DROP TABLE IF EXISTS public.knowledge_document_chunks, "
            "public.knowledge_document_sources, public.knowledge_index_profiles"
        )
        if version < 50:
            conn.execute(
                "DROP TABLE IF EXISTS public.shared_resource_heads, public.shared_resource_versions"
            )

        # Let PostgreSQL parse the SQL, without running a shell-capable psql
        # interpreter on archive contents. Only COPY data needs client framing.
        batch = bytearray()
        for line in stream:
            if re.fullmatch(rb"\\(?:un)?restrict [A-Za-z0-9]+", line.rstrip()):
                continue
            if not (line.startswith(b"COPY ") and line.rstrip().endswith(b" FROM stdin;")):
                batch.extend(line)
                continue
            conn.execute(bytes(batch))
            batch.clear()
            with conn.cursor().copy(line) as copy:
                for row in stream:
                    if row.rstrip(b"\r\n") == b"\\.":
                        break
                    copy.write(row)
                else:
                    raise ValueError("incomplete PostgreSQL COPY")
        if batch:
            conn.execute(bytes(batch))
        conn.execute("SET LOCAL search_path = public")
        if conn.execute("SELECT version FROM _schema_version").fetchall() != [(version,)]:
            raise ValueError("PostgreSQL dump and manifest schema versions differ")
        for step in range(version + 1, 52):
            conn.execute(migrations[step].read_bytes())


def restore_postgres(
    conninfo: str, dump_file: Path, *, preserve_memory: bool = False, archive_version: int = 0
) -> None:
    pg_restore = _require_tool("pg_restore")
    with tempfile.TemporaryDirectory() as scratch:
        flags = (
            _preserve_memory(pg_restore, conninfo, dump_file, Path(scratch) / "restore.list")
            if preserve_memory
            else []
        )
        legacy = 48 <= archive_version < 51
        script = Path(scratch) / "restore.sql"
        target = (
            ["--file", str(script)] if legacy else ["--single-transaction", "--dbname", conninfo]
        )
        proc = subprocess.run(
            [
                pg_restore,
                "--exit-on-error",
                "--clean",
                "--if-exists",
                "--no-owner",
                *flags,
                *target,
                str(dump_file),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise MossworkError(
                ErrorCode.INTERNAL_ERROR,
                f"pg_restore failed: {proc.stderr.strip() or proc.stdout.strip()}",
            )
        if legacy:
            try:
                _restore_legacy(conninfo, script, archive_version)
            except (psycopg.Error, ValueError, OSError) as exc:
                raise MossworkError(ErrorCode.INTERNAL_ERROR, "pg_restore failed") from exc
