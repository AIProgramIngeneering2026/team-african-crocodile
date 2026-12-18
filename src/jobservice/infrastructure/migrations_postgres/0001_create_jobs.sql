-- 0001 (PostgreSQL): the jobs table — the same columns, rules and names as migrations/0001_create_jobs.sql (SQLite).
-- JSON stays TEXT on purpose: the stored params/result must come back byte for byte as the Tool produced them
-- (JSONB would reorder keys and normalise numbers). Timestamps are real TIMESTAMPTZ values in UTC.
CREATE TABLE jobs (
    id                  TEXT PRIMARY KEY,                       -- UUIDv4 (ADR-0004)
    operation           TEXT NOT NULL,
    params_json         TEXT NOT NULL,
    idempotency_key     TEXT NOT NULL,
    request_hash        TEXT NOT NULL,                          -- SHA-256 of the body as sent (ADR-0003)
    tool_version        TEXT NOT NULL,
    correlation_id      TEXT NOT NULL,
    status              TEXT NOT NULL CHECK (status IN ('created', 'running', 'done', 'error')),
    result_json         TEXT,
    error_code          TEXT,
    error_message       TEXT,
    error_details_json  TEXT,
    created_at          TIMESTAMPTZ NOT NULL,
    started_at          TIMESTAMPTZ,
    finished_at         TIMESTAMPTZ,
    CONSTRAINT uq_jobs_idempotency_key UNIQUE (idempotency_key),
    CONSTRAINT ck_jobs_result_only_when_done  CHECK ((status = 'done')  = (result_json IS NOT NULL)),
    CONSTRAINT ck_jobs_error_only_when_error  CHECK ((status = 'error') = (error_code IS NOT NULL AND error_message IS NOT NULL)),
    CONSTRAINT ck_jobs_finished_when_final    CHECK ((status IN ('done', 'error')) = (finished_at IS NOT NULL)),
    CONSTRAINT ck_jobs_started_when_running   CHECK (status <> 'running' OR started_at IS NOT NULL)
);

CREATE INDEX ix_jobs_unfinished ON jobs (status) WHERE status IN ('created', 'running');
