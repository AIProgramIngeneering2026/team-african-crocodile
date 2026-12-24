-- 0003 (PostgreSQL): operator advice — as migrations/0003_create_proposals.sql (SQLite). Only ADDS two tables.
CREATE TABLE job_proposals (
    id              TEXT PRIMARY KEY,
    job_id          TEXT NOT NULL UNIQUE REFERENCES jobs (id),
    action          TEXT NOT NULL CHECK (length(action) > 0),
    reason          TEXT NOT NULL CHECK (length(trim(reason)) > 0),
    evidence_json   TEXT NOT NULL,
    confidence      DOUBLE PRECISION NOT NULL CHECK (confidence >= 0 AND confidence <= 1),
    context_json    TEXT NOT NULL,
    agent_version   TEXT NOT NULL,
    correlation_id  TEXT NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL
);

CREATE TABLE proposal_decisions (
    proposal_id     TEXT PRIMARY KEY REFERENCES job_proposals (id),
    choice          TEXT NOT NULL CHECK (choice IN ('accept', 'reject')),
    comment         TEXT NOT NULL CHECK (length(trim(comment)) > 0),
    operator        TEXT NOT NULL CHECK (length(operator) > 0),
    decided_at      TIMESTAMPTZ NOT NULL,
    correlation_id  TEXT NOT NULL
);
