"""Which database the service uses: a SQLite file or a PostgreSQL URL (Practice 7, item 7.4; ADR-0008).

A *target* is what the operator configures: `JOBSERVICE_DATABASE_URL=postgresql://…` (the service, Compose) or a
SQLite file path (`JOBSERVICE_DB`, tests and quick local runs). The CLI and the composition root call these
functions and never branch on the database themselves.
"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from jobservice.infrastructure import migrator as sqlite_migrator

POSTGRES_SCHEMES = ("postgresql://", "postgres://")


def is_postgres(target: str | Path) -> bool:
    return isinstance(target, str) and target.startswith(POSTGRES_SCHEMES)


def describe(target: str | Path) -> str:
    """The target as it may be printed or logged: a PostgreSQL URL without its password."""
    if not is_postgres(target):
        return str(target)
    parts = urlsplit(str(target))
    if parts.password is None:
        return str(target)
    host = parts.hostname or ""
    netloc = f"{parts.username}:***@{host}" + (f":{parts.port}" if parts.port else "")
    return urlunsplit(parts._replace(netloc=netloc))


def password_of(target: str | Path) -> str | None:
    return urlsplit(str(target)).password if is_postgres(target) else None


def _backend(target: str | Path):  # noqa: ANN202 — a module
    if is_postgres(target):
        from jobservice.infrastructure import postgres_migrator  # imported only when PostgreSQL is used

        return postgres_migrator
    return sqlite_migrator


def migrate(target: str | Path) -> list[int]:
    return _backend(target).migrate(target)


def pending(target: str | Path) -> list[sqlite_migrator.Migration]:
    return _backend(target).pending(target)


def current_version(target: str | Path) -> int:
    return _backend(target).current_version(target)


def assert_current(target: str | Path) -> None:
    _backend(target).assert_current(target)


def open_repository(target: str | Path):  # noqa: ANN201 — JobRepository + StorageProbe
    """The repository of the service for this target (the schema must be current: see `assert_current`)."""
    if is_postgres(target):
        from jobservice.infrastructure.postgres_job_repository import PostgresJobRepository

        return PostgresJobRepository(str(target))
    from jobservice.infrastructure.sqlite_job_repository import SqliteJobRepository

    return SqliteJobRepository(target)
