"""Command line: `python -m jobservice {migrate|status|serve|transfer}`.

    python -m jobservice migrate   apply pending migrations (creates the SQLite file if needed)
    python -m jobservice status    show the schema version and pending migrations
    python -m jobservice serve     start the HTTP API (refuses to start if migrations are pending)
    python -m jobservice transfer --from FILE.db [--to URL]
                                   copy the Jobs of a SQLite file into PostgreSQL (docs/storage-transfer.md)

The database is JOBSERVICE_DATABASE_URL (postgresql://…) if set, else the SQLite file JOBSERVICE_DB (ADR-0008).
`--db PATH_OR_URL` overrides both for any command; `--host` / `--port` for `serve`.
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import replace

from jobservice.infrastructure import storage
from jobservice.infrastructure.migrator import MigrationError, SchemaNotCurrent
from jobservice.server import Settings, serve


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="jobservice", description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=["migrate", "status", "serve", "transfer"])
    parser.add_argument("--db", help="SQLite file or postgresql:// URL "
                        "(default: $JOBSERVICE_DATABASE_URL, else $JOBSERVICE_DB or var/jobservice.db)")
    parser.add_argument("--host")
    parser.add_argument("--port", type=int)
    parser.add_argument("--from", dest="source", help="transfer: the SQLite file to read (it is not changed)")
    parser.add_argument("--to", dest="dest", help="transfer: postgresql:// URL (default: the --db / env target)")
    args = parser.parse_args(argv)

    settings = Settings.from_env()
    overrides = {k: v for k, v in {"host": args.host, "port": args.port}.items() if v is not None}
    if args.db is not None:  # one --db for both kinds: a URL means PostgreSQL, anything else a SQLite file
        overrides.update({"database_url": args.db, "db_path": args.db} if storage.is_postgres(args.db)
                         else {"database_url": None, "db_path": args.db})
    settings = replace(settings, **overrides)
    target, shown = settings.target, storage.describe(settings.target)  # `shown` never has the password

    try:
        if args.command == "migrate":
            applied = storage.migrate(target)
            if applied:
                print(f"{shown}: applied {', '.join(f'{v:04d}' for v in applied)}")
            else:
                print(f"{shown}: schema is up to date (version {storage.current_version(target)})")
        elif args.command == "status":
            todo = storage.pending(target)
            print(f"{shown}: version {storage.current_version(target)}, "
                  f"pending: {', '.join(f'{m.version:04d}_{m.name}' for m in todo) or 'none'}")
        elif args.command == "transfer":
            return _transfer(args.source, args.dest or target)
        else:
            serve(settings)
    except (MigrationError, SchemaNotCurrent) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


def _transfer(source: str | None, dest: str) -> int:
    from jobservice.infrastructure.transfer import TransferError, transfer  # needs psycopg: imported on use

    if not source or not storage.is_postgres(dest):
        print("error: transfer needs --from FILE.db and a postgresql:// target (--to or JOBSERVICE_DATABASE_URL)",
              file=sys.stderr)
        return 2
    try:
        report = transfer(source, dest)
    except TransferError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"{source} -> {storage.describe(dest)}: jobs in source {report.jobs_in_source}, "
          f"copied {report.jobs_copied}, skipped (already there) {report.jobs_skipped}, "
          f"history records copied {report.history_copied}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
