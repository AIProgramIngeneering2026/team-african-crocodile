"""Move the Jobs of a SQLite database into PostgreSQL (task 7.4, docs/storage-transfer.md).

    python -m jobservice transfer --from var/jobservice.db --to postgresql://user:pass@host:5432/db

Rules:
* both schemas must be current (run `migrate` on each first); nothing here creates tables;
* the SQLite file is only read (opened `mode=ro`): the old database stays as it was, a fallback;
* everything is written in ONE PostgreSQL transaction: either all new Jobs and their history arrive, or none;
* a Job whose id already exists in PostgreSQL is skipped, so running the command twice is harmless;
* the same idempotency key on a different Job in PostgreSQL is a conflict: the whole transfer is rolled back,
  because silently dropping either Job would break the promise of ADR-0003;
* rows are copied as they are (status, result, error, timestamps): no Tool is re-run.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

import psycopg

from jobservice.infrastructure import migrator, postgres_migrator

JOB_COLUMNS = (
    "id", "operation", "params_json", "idempotency_key", "request_hash", "tool_version", "correlation_id",
    "status", "result_json", "error_code", "error_message", "error_details_json",
    "created_at", "started_at", "finished_at",
)
HISTORY_COLUMNS = ("job_id", "from_status", "to_status", "error_code", "at")


class TransferError(Exception):
    """The transfer did not happen; nothing was written to PostgreSQL."""


@dataclass(frozen=True)
class TransferReport:
    jobs_in_source: int
    jobs_copied: int
    jobs_skipped: int  # already present in PostgreSQL
    history_copied: int


def _read_source(sqlite_path: str | Path) -> tuple[list[tuple], list[tuple]]:
    migrator.assert_current(sqlite_path)
    uri = f"file:{quote(str(Path(sqlite_path).resolve()))}?mode=ro"
    with sqlite3.connect(uri, uri=True) as conn:
        jobs = conn.execute(f"SELECT {', '.join(JOB_COLUMNS)} FROM jobs ORDER BY created_at, id").fetchall()
        history = conn.execute(f"SELECT {', '.join(HISTORY_COLUMNS)} FROM job_history ORDER BY id").fetchall()
    return jobs, history


def transfer(sqlite_path: str | Path, postgres_url: str) -> TransferReport:
    jobs, history = _read_source(sqlite_path)
    postgres_migrator.assert_current(postgres_url)
    with postgres_migrator.connect(postgres_url) as conn, conn.transaction():
        existing = {row[0] for row in conn.execute("SELECT id FROM jobs")}
        new_jobs = [row for row in jobs if row[0] not in existing]
        new_ids = {row[0] for row in new_jobs}
        try:
            with conn.cursor() as cur:
                cur.executemany(
                    f"INSERT INTO jobs ({', '.join(JOB_COLUMNS)}) VALUES ({', '.join(['%s'] * len(JOB_COLUMNS))})",
                    new_jobs,
                )
                new_history = [row for row in history if row[0] in new_ids]
                cur.executemany(
                    f"INSERT INTO job_history ({', '.join(HISTORY_COLUMNS)}) "
                    f"VALUES ({', '.join(['%s'] * len(HISTORY_COLUMNS))})",
                    new_history,
                )
        except psycopg.errors.UniqueViolation as exc:
            raise TransferError("an idempotency key of the source is already used by another Job in PostgreSQL; "
                                "nothing was transferred") from exc
        except psycopg.Error as exc:
            raise TransferError(f"PostgreSQL refused the data, nothing was transferred: "
                                f"{str(exc).splitlines()[0]}") from exc
    return TransferReport(len(jobs), len(new_jobs), len(jobs) - len(new_jobs), len(new_history))
