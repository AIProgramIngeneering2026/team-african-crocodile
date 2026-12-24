-- 0003: operator advice (Practice 8, docs/advice-contract.md section 5). Only ADDS two tables; jobs is unchanged.
-- The agent's checked answer and the human decision are separate rows, each written once and never updated.
CREATE TABLE job_proposals (
    id              TEXT PRIMARY KEY,                           -- UUIDv4
    job_id          TEXT NOT NULL UNIQUE REFERENCES jobs (id),  -- one proposal per Job: decides concurrent requests
    action          TEXT NOT NULL CHECK (length(action) > 0),
    reason          TEXT NOT NULL CHECK (length(trim(reason)) > 0),
    evidence_json   TEXT NOT NULL,                              -- [{"field": ..., "value": ...}, ...]
    confidence      REAL NOT NULL CHECK (confidence >= 0 AND confidence <= 1),
    context_json    TEXT NOT NULL,                              -- exactly what the agent saw
    agent_version   TEXT NOT NULL,
    correlation_id  TEXT NOT NULL,                              -- the request that asked for the analysis
    created_at      TEXT NOT NULL                               -- ISO 8601, UTC
);

CREATE TABLE proposal_decisions (
    proposal_id     TEXT PRIMARY KEY REFERENCES job_proposals (id),  -- one decision per proposal: the first is final
    choice          TEXT NOT NULL CHECK (choice IN ('accept', 'reject')),
    comment         TEXT NOT NULL CHECK (length(trim(comment)) > 0),
    operator        TEXT NOT NULL CHECK (length(operator) > 0),
    decided_at      TEXT NOT NULL,                              -- server time, ISO 8601, UTC
    correlation_id  TEXT NOT NULL                               -- the request that recorded the decision
);
