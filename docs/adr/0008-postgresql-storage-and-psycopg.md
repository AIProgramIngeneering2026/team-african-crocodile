# ADR-0008: PostgreSQL as the service's database; psycopg as the only runtime dependency

- **Date:** 2026-12-18
- **Status:** Accepted (Practice 7). Supersedes the "SQLite" and "no third-party package" parts of ADR-0006 for the
  running service; SQLite stays for tests and quick local runs.
- **Deciders:** БалчаНМ, ТегеньСБ

## Context and constraints

- Practice 7, item 7.4: the project works with a server DBMS (PostgreSQL or comparable); SQLite does not count. The
  schema is created and changed by migrations; an existing Job must be moved from the old database to the new one
  and be readable through the application.
- Item 7.3: readiness must report "not ready" while the database is down and recover **without restarting** the
  application. Item 7.5: one command starts the application and the database from a clean clone.
- `JobRepository` (ADR-0005) already hides storage from the Dispatcher; the SQLite implementation (ADR-0006) is
  the reference: one transaction for the Job row and its history row, UNIQUE idempotency key, no SQL in answers.
- ADR-0006 promised no third-party runtime package. A server DBMS cannot be reached without a driver.

## Decision

1. **PostgreSQL 16** is the database of the running service (Compose, item 7.5). It is selected by
   `JOBSERVICE_DATABASE_URL=postgresql://…`; without it the service uses the SQLite file `JOBSERVICE_DB` as before.
   `infrastructure/storage.py` is the only place that decides which one.
2. **Driver: `psycopg[binary]` 3.x** — the only runtime dependency (`requirements.txt`, `pyproject.toml`). Only
   `infrastructure/` may import it (`tests/test_core_boundaries.py`). Binary wheels: no compiler, no libpq to install.
3. **Same contract, second implementation:** `PostgresJobRepository` implements `JobRepository` exactly like
   `SqliteJobRepository` — the parametrised `repo` fixture runs every storage, Dispatcher and villainy test against
   memory, SQLite **and** PostgreSQL.
4. **Migrations:** `migrations_postgres/NNNN_name.sql` with the same versions and names as the SQLite files, the same
   `schema_migrations` rules (checksums, an applied file is never edited), each migration in its own transaction,
   an advisory lock against two parallel `migrate` runs. JSON stays `TEXT` (byte-for-byte what the Tool produced),
   timestamps are `TIMESTAMPTZ`.
5. **A connection per operation, `connect_timeout = 3 s`.** No pool and no long-lived connection: after the
   database comes back the next request simply connects again — readiness recovers without a restart. Driver
   errors become `StorageUnavailable` (503) as with SQLite.
6. **Moving data:** `python -m jobservice transfer --from <sqlite file> --to <postgresql url>` copies Jobs and their
   history in ONE PostgreSQL transaction; a Job that is already there is skipped, so the command can be repeated.

## Alternatives considered

| Alternative | Why not |
|---|---|
| Keep SQLite | Item 7.4 asks for a server DBMS; one file cannot be shared by several containers. |
| SQLAlchemy / an ORM | A large dependency for 6 queries; the repository already is the abstraction. |
| `psycopg2` | Maintenance mode; psycopg 3 has binary wheels for every Python we support. |
| Writing the PostgreSQL wire protocol ourselves | Unsafe and slow to get right (auth, TLS, types). |
| A connection pool (`psycopg_pool`) | One more dependency; a pool needs its own health and reconnect rules. A connection per call costs ≈ 1–3 ms locally, far below a Job's budget. Revisit below. |
| JSONB for params and results | Reorders keys and normalises numbers: the stored Job would differ from the one the Tool produced (task 5.6). |

## Consequences and cost

- **+** The same tests prove both implementations; the Dispatcher and the API did not change.
- **+** Readiness and recovery come for free: no stale connection to repair.
- **−** One third-party runtime package (pinned to `>=3.2,<4`), allowed only in `infrastructure/`.
- **−** A new connection per call: fine for a teaching service, too slow under high load.
- **−** PostgreSQL tests need a server: CI starts a `postgres:16` service; locally they are skipped unless
  `JOBSERVICE_TEST_DATABASE_URL` is set (`make test-postgres` with the Compose database).

## Revisit when

- load grows: add a pool (`psycopg_pool`) with a health check of its own;
- SQLite is no longer used anywhere: remove its implementation and migrations.
