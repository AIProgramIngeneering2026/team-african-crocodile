"""PostgreSQL implementation of JobRepository (Practice 7, item 7.4; ADR-0008).

The same contract as `SqliteJobRepository` — the parametrised `repo` fixture runs the same tests on both:
* the schema comes only from migrations (`postgres_migrator.py`); this class never creates tables;
* one connection per call (`connect_timeout` 3 s), nothing shared between threads, no connection kept open.
  After an outage the next call simply connects again: readiness recovers without a restart (item 7.3);
* `add` = INSERT jobs + INSERT job_history in ONE transaction; `save` = SELECT … FOR UPDATE, UPDATE jobs and, if
  the status changed, INSERT job_history in ONE transaction — two writers on one Job cannot lose an update;
* the UNIQUE constraint on `idempotency_key` decides a race of two requests with one key (ADR-0003, decision 5);
* driver errors never leave this module raw: "database not reachable" -> StorageUnavailable (503); the SQL text and
  the host go to the log only, the password never (it is not part of any message we write).
"""

from __future__ import annotations

import json
import logging
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator, Mapping

import psycopg
from psycopg import errors

from jobservice.application.ports import DuplicateIdempotencyKey, HistoryRecord, JobStateConflict, StorageUnavailable
from jobservice.application.proposals import Decision, DecisionExists, Proposal, ProposalExists
from jobservice.domain.job import Job, JobError, JobStatus

logger = logging.getLogger(__name__)

CONNECT_TIMEOUT_S = 3
_FINAL = (JobStatus.DONE.value, JobStatus.ERROR.value)
_JOB_COLUMNS = (
    "id, operation, params_json, idempotency_key, request_hash, tool_version, correlation_id, status, "
    "result_json, error_code, error_message, error_details_json, created_at, started_at, finished_at"
)
_PROPOSAL_COLUMNS = (
    "id, job_id, action, reason, evidence_json, confidence, context_json, agent_version, correlation_id, created_at"
)
_DECISION_COLUMNS = "proposal_id, choice, comment, operator, decided_at, correlation_id"


def _dump(value: Mapping[str, Any] | None) -> str | None:
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _dump_list(value: list[Any]) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _load(text: str | None) -> Any:
    return None if text is None else json.loads(text)


class PostgresJobRepository:
    def __init__(self, url: str) -> None:
        self._url = url

    # ---- connections and transactions -------------------------------------------------------------
    @contextmanager
    def _connection(self) -> Iterator[psycopg.Connection]:
        try:
            conn = psycopg.connect(self._url, autocommit=True, connect_timeout=CONNECT_TIMEOUT_S)
        except psycopg.OperationalError as exc:
            logger.error("cannot connect to the database: %s", str(exc).strip().splitlines()[0])
            raise StorageUnavailable("database is not available") from exc
        try:
            yield conn
        except (psycopg.OperationalError, errors.UndefinedTable) as exc:  # connection lost, schema missing ...
            logger.error("database operation failed: %s", str(exc).strip().splitlines()[0])
            raise StorageUnavailable("database is not available") from exc
        finally:
            conn.close()

    @contextmanager
    def _transaction(self) -> Iterator[psycopg.Connection]:
        with self._connection() as conn, conn.transaction():
            yield conn

    # ---- JobRepository ----------------------------------------------------------------------------
    def add(self, job: Job) -> None:
        try:
            with self._transaction() as conn:
                conn.execute(
                    f"INSERT INTO jobs ({_JOB_COLUMNS}) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (
                        job.id,
                        job.operation,
                        _dump(dict(job.params)),
                        job.idempotency_key,
                        job.request_hash,
                        job.tool_version,
                        job.correlation_id,
                        *self._mutable_values(job),
                        job.created_at,
                        job.started_at,
                        job.finished_at,
                    ),
                )
                self._insert_history(conn, job, None)
        except errors.UniqueViolation as exc:
            owner = self._job_id_for_key(job.idempotency_key)
            if owner is not None and owner != job.id:
                raise DuplicateIdempotencyKey(job.idempotency_key, owner) from exc
            if self.get(job.id) is not None:
                raise ValueError(f"Job {job.id} already exists") from exc
            raise

    def save(self, job: Job) -> None:
        with self._transaction() as conn:
            row = conn.execute("SELECT status FROM jobs WHERE id = %s FOR UPDATE", (job.id,)).fetchone()
            if row is None:
                raise LookupError(f"Job {job.id} was never added")
            stored = row[0]
            if stored in _FINAL and stored != job.status.value:
                raise JobStateConflict(job.id, stored, job.status.value)
            conn.execute(
                "UPDATE jobs SET status = %s, result_json = %s, error_code = %s, error_message = %s, "
                "error_details_json = %s, started_at = %s, finished_at = %s WHERE id = %s",
                (*self._mutable_values(job), job.started_at, job.finished_at, job.id),
            )
            if stored != job.status.value:
                self._insert_history(conn, job, stored)

    def get(self, job_id: str) -> Job | None:
        with self._connection() as conn:
            row = conn.execute(f"SELECT {_JOB_COLUMNS} FROM jobs WHERE id = %s", (job_id,)).fetchone()
        return None if row is None else self._to_job(row)

    def find_by_key(self, idempotency_key: str) -> Job | None:
        with self._connection() as conn:
            row = conn.execute(
                f"SELECT {_JOB_COLUMNS} FROM jobs WHERE idempotency_key = %s", (idempotency_key,)
            ).fetchone()
        return None if row is None else self._to_job(row)

    def find_unfinished(self) -> list[Job]:
        with self._connection() as conn:
            rows = conn.execute(
                f"SELECT {_JOB_COLUMNS} FROM jobs WHERE status IN ('created', 'running') ORDER BY created_at"
            ).fetchall()
        return [self._to_job(r) for r in rows]

    # ---- diagnostics and health -------------------------------------------------------------------
    def history(self, job_id: str) -> list[HistoryRecord]:
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT job_id, from_status, to_status, at, error_code FROM job_history WHERE job_id = %s ORDER BY id",
                (job_id,),
            ).fetchall()
        return [HistoryRecord(r[0], r[1], r[2], r[3], r[4]) for r in rows]

    def ping(self) -> None:
        """Readiness (item 7.3): the server answers AND our schema is there."""
        with self._connection() as conn:
            conn.execute("SELECT 1 FROM jobs LIMIT 1").fetchall()

    def __len__(self) -> int:
        with self._connection() as conn:
            row = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()
        return int(row[0]) if row else 0

    # ---- internals --------------------------------------------------------------------------------
    @staticmethod
    def _insert_history(conn: psycopg.Connection, job: Job, from_status: str | None) -> None:
        at = job.finished_at or job.started_at or job.created_at
        conn.execute(
            "INSERT INTO job_history (job_id, from_status, to_status, error_code, at) VALUES (%s, %s, %s, %s, %s)",
            (job.id, from_status, job.status.value, job.error.code if job.error else None, at),
        )

    def _job_id_for_key(self, key: str) -> str | None:
        with self._connection() as conn:
            row = conn.execute("SELECT id FROM jobs WHERE idempotency_key = %s", (key,)).fetchone()
        return None if row is None else row[0]

    @staticmethod
    def _mutable_values(job: Job) -> tuple[Any, ...]:
        err = job.error
        return (
            job.status.value,
            _dump(dict(job.result)) if job.result is not None else None,
            err.code if err else None,
            err.message if err else None,
            _dump(dict(err.details)) if err and err.details is not None else None,
        )

    # ---- ProposalRepository (Practice 8): rows written once; UNIQUE / PRIMARY KEY decide races --------------
    def add_proposal(self, proposal: Proposal) -> None:
        try:
            with self._transaction() as conn:
                conn.execute(
                    f"INSERT INTO job_proposals ({_PROPOSAL_COLUMNS}) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (proposal.id, proposal.job_id, proposal.action, proposal.reason,
                     _dump_list(proposal.evidence_list()), proposal.confidence, _dump(dict(proposal.context)),
                     proposal.agent_version, proposal.correlation_id, proposal.created_at),
                )
        except errors.UniqueViolation as exc:
            winner = self.proposal_for_job(proposal.job_id)
            if winner is None:  # pragma: no cover — the unique row cannot disappear
                raise
            raise ProposalExists(winner) from exc
        except errors.ForeignKeyViolation as exc:
            raise LookupError(f"Job {proposal.job_id} does not exist") from exc

    def proposal_for_job(self, job_id: str) -> Proposal | None:
        return self._one_proposal("job_id", job_id)

    def get_proposal(self, proposal_id: str) -> Proposal | None:
        return self._one_proposal("id", proposal_id)

    def add_decision(self, decision: Decision) -> None:
        try:
            with self._transaction() as conn:
                conn.execute(
                    f"INSERT INTO proposal_decisions ({_DECISION_COLUMNS}) VALUES (%s, %s, %s, %s, %s, %s)",
                    (decision.proposal_id, decision.choice, decision.comment, decision.operator,
                     decision.decided_at, decision.correlation_id),
                )
        except errors.UniqueViolation as exc:
            winner = self.decision_for(decision.proposal_id)
            if winner is None:  # pragma: no cover
                raise
            raise DecisionExists(winner) from exc
        except errors.ForeignKeyViolation as exc:
            raise LookupError(f"Proposal {decision.proposal_id} does not exist") from exc

    def decision_for(self, proposal_id: str) -> Decision | None:
        with self._connection() as conn:
            row = conn.execute(f"SELECT {_DECISION_COLUMNS} FROM proposal_decisions WHERE proposal_id = %s",
                               (proposal_id,)).fetchone()
        if row is None:
            return None
        return Decision(row[0], row[1], row[2], row[3], _utc(row[4]), row[5])

    def _one_proposal(self, column: str, value: str) -> Proposal | None:
        assert column in ("id", "job_id")  # never user input
        with self._connection() as conn:
            row = conn.execute(f"SELECT {_PROPOSAL_COLUMNS} FROM job_proposals WHERE {column} = %s",
                               (value,)).fetchone()
        if row is None:
            return None
        return Proposal(id=row[0], job_id=row[1], action=row[2], reason=row[3],
                        evidence=tuple((e["field"], e["value"]) for e in json.loads(row[4])),
                        confidence=row[5], context=json.loads(row[6]), agent_version=row[7],
                        correlation_id=row[8], created_at=_utc(row[9]))

    @staticmethod
    def _to_job(row: tuple[Any, ...]) -> Job:
        (job_id, operation, params_json, key, req_hash, tool_version, corr, status,
         result_json, err_code, err_message, err_details_json, created, started, finished) = row
        error = JobError(err_code, err_message, _load(err_details_json)) if err_code is not None else None
        return Job.restore(
            job_id=job_id,
            operation=operation,
            params=_load(params_json),
            idempotency_key=key,
            request_hash=req_hash,
            tool_version=tool_version,
            correlation_id=corr,
            status=status,
            result=_load(result_json),
            error=error,
            created_at=_utc(created),
            started_at=_utc(started),
            finished_at=_utc(finished),
        )


def _utc(value: datetime | None) -> datetime | None:
    """TIMESTAMPTZ comes back in the session's time zone; Jobs keep UTC."""
    return None if value is None else value.astimezone(timezone.utc)
