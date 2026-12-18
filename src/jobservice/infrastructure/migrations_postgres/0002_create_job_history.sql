-- 0002 (PostgreSQL): history of Job transitions — as migrations/0002_create_job_history.sql (SQLite).
-- A row is written in the SAME transaction as the change of jobs.status: both or neither.
CREATE TABLE job_history (
    id              BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,   -- order of events
    job_id          TEXT NOT NULL REFERENCES jobs (id),
    from_status     TEXT CHECK (from_status IS NULL OR from_status IN ('created', 'running', 'done', 'error')),
    to_status       TEXT NOT NULL CHECK (to_status IN ('created', 'running', 'done', 'error')),
    error_code      TEXT,
    at              TIMESTAMPTZ NOT NULL
);

CREATE INDEX ix_job_history_job_id ON job_history (job_id, id);

INSERT INTO job_history (job_id, from_status, to_status, error_code, at)
SELECT id, NULL, status, error_code, COALESCE(finished_at, started_at, created_at)
FROM jobs
ORDER BY created_at;
