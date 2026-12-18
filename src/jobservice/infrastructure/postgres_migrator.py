"""Schema migrations for PostgreSQL (Practice 7, item 7.4; ADR-0008).

The same rules as `migrator.py` (SQLite) — numbered files, a `schema_migrations` table with checksums, an applied
file is never edited, the service never creates tables at startup — on the PostgreSQL files in
`migrations_postgres/`. The versions and names are the same as for SQLite, so both histories mean the same schema.

PostgreSQL specifics:
  * every migration runs in its own transaction together with its row in `schema_migrations` (DDL is transactional);
  * an advisory lock makes two `migrate` runs at the same time (two containers starting) wait for each other.
"""

from __future__ import annotations

from pathlib import Path

import psycopg

from jobservice.infrastructure.migrator import (
    Migration,
    MigrationError,
    SchemaNotCurrent,
    check_history,
    load_migrations,
)

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations_postgres"
CONNECT_TIMEOUT_S = 3
_LOCK_ID = 7_200_000_007  # any constant: "the migrations of jobservice"

_VERSION_TABLE = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version     INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    checksum    TEXT NOT NULL,
    applied_at  TIMESTAMPTZ NOT NULL DEFAULT now()
)
"""


def connect(url: str) -> psycopg.Connection:
    try:
        return psycopg.connect(url, autocommit=True, connect_timeout=CONNECT_TIMEOUT_S)
    except psycopg.OperationalError as exc:  # the driver's text names host and port, never the password
        raise MigrationError(f"cannot connect to the database: {str(exc).strip().splitlines()[0]}") from exc


def _applied(conn: psycopg.Connection) -> dict[int, tuple[str, str]]:
    conn.execute(_VERSION_TABLE)
    rows = conn.execute("SELECT version, name, checksum FROM schema_migrations ORDER BY version").fetchall()
    return {version: (name, checksum) for version, name, checksum in rows}


def pending(url: str, directory: Path = MIGRATIONS_DIR) -> list[Migration]:
    known = load_migrations(directory)
    with connect(url) as conn:
        applied = _applied(conn)
    check_history(applied, known)
    return [m for m in known if m.version not in applied]


def current_version(url: str) -> int:
    with connect(url) as conn:
        return max(_applied(conn), default=0)


def migrate(url: str, directory: Path = MIGRATIONS_DIR) -> list[int]:
    """Apply every pending migration in order. Returns the versions applied now (empty if up to date)."""
    known = load_migrations(directory)
    with connect(url) as conn:
        conn.execute("SELECT pg_advisory_lock(%s)", (_LOCK_ID,))
        try:
            applied = _applied(conn)
            check_history(applied, known)
            applied_now: list[int] = []
            for migration in known:
                if migration.version in applied:
                    continue
                _apply(conn, migration)
                applied_now.append(migration.version)
            return applied_now
        finally:
            conn.execute("SELECT pg_advisory_unlock(%s)", (_LOCK_ID,))


def _apply(conn: psycopg.Connection, migration: Migration) -> None:
    try:
        with conn.transaction():
            conn.execute(migration.sql.encode("utf-8"))  # bytes: one simple query, no parameters
            conn.execute(
                "INSERT INTO schema_migrations (version, name, checksum) VALUES (%s, %s, %s)",
                (migration.version, migration.name, migration.checksum),
            )
    except psycopg.Error as exc:
        raise MigrationError(f"migration {migration.version:04d}_{migration.name} failed: {exc}") from exc


def assert_current(url: str, directory: Path = MIGRATIONS_DIR) -> None:
    """Called by the service at startup. It never changes the schema itself."""
    todo = pending(url, directory)
    if todo:
        names = ", ".join(f"{m.version:04d}_{m.name}" for m in todo)
        raise SchemaNotCurrent(f"database needs migrations {names}: run `python -m jobservice migrate`")
