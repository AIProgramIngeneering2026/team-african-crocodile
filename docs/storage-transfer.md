# Moving the Jobs from SQLite to PostgreSQL (task 7.4)

Practice 7 switches the service from a SQLite file (ADR-0006) to PostgreSQL (ADR-0008). The Jobs that already
exist must keep working: `GET /jobs/{id}` gives the same answer, and a repeat with the same `Idempotency-Key`
returns the same Job instead of creating a new one.

## The command

```bash
python -m jobservice migrate --db postgresql://jobservice:PASSWORD@localhost:5432/jobservice   # schema first
python -m jobservice transfer --from var/jobservice.db --to postgresql://jobservice:PASSWORD@localhost:5432/jobservice
```

`--to` may be left out when `JOBSERVICE_DATABASE_URL` is set. The output shows the URL with `***` instead of the
password:

```
var/jobservice.db -> postgresql://jobservice:***@localhost:5432/jobservice: jobs in source 1, copied 1,
skipped (already there) 0, history records copied 3
```

## What it guarantees (src/jobservice/infrastructure/transfer.py)

| Rule | Why |
|---|---|
| Both schemas must be current; the command creates no tables | the schema comes only from migrations (ADR-0006, ADR-0008) |
| The SQLite file is opened read-only | the old database stays untouched: a fallback if something goes wrong |
| One PostgreSQL transaction for everything | either every new Job and its history arrive, or nothing does |
| A Job whose `id` is already in PostgreSQL is skipped | running the command twice is harmless |
| The same `Idempotency-Key` on a *different* Job in PostgreSQL rolls everything back | dropping either Job silently would break ADR-0003 |
| Rows are copied as they are | no Tool runs again; status, result, error and timestamps stay as they were |

Practice 8: the command moves Jobs and their history only. Proposals and operator decisions
(`job_proposals`, `proposal_decisions`) are not transferred; a moved Job can be analysed again on the new database.

## Procedure in production

1. Stop the old service (it must not create Jobs during the move).
2. `migrate` the PostgreSQL database; `transfer`; check the counts.
3. Start the service with `JOBSERVICE_DATABASE_URL`; check one known Job with `GET /jobs/{id}`.
4. Keep the SQLite file until the new service has run for a while.

## Proof

* `tests/test_storage_transfer.py` (runs when `JOBSERVICE_TEST_DATABASE_URL` is set: CI and `make test-postgres`):
  the Job is read unchanged through the application, the idempotency key still works, a second run copies nothing,
  the source file does not change, and a key conflict rolls everything back.
* The manual run with real servers is in the report `teams/african-crocodile/p7.md`, section «Хранение и перенос данных».
