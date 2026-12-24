"""AnalysisService — the scenario "the agent suggests, the operator decides" (Practice 8; docs/advice-contract.md).

request(job_id)            1. Job exists                          -> else JobNotFound            (404)
                           2. its operation can be analysed       -> else AnalysisNotSupported   (422)
                           3. Job finished (done / error)          -> else JobNotFinished         (409)
                           4. a proposal exists -> return it, the agent is NOT called            (200)
                           5. context = allowlist of the Job; ask the agent (timeout)  -> 504 / 502
                           6. check the answer                    -> else SuggestionRejected     (502)
                           7. store; a concurrent request that stored first wins and is returned (201 / 200)
read(job_id)               the proposal and the decision, or JobNotFound / ProposalNotFound
decide(proposal_id, body)  checked body; first decision stored with SERVER time (201); the same choice and
                           comment again returns it unchanged (200); anything else -> DecisionConflict (409)

Steps 1–4 come before any call to the agent. Nothing here writes a Job, runs a Tool of an operation or calls
OpenWeatherMap: accepting records consent only (docs/advice-plan.md, section 2).

Log (item 8.6, docs/observability.md §6): one record per step — `proposal.created`, `proposal.replayed`,
`proposal.refused` (with the reason), `decision.recorded`, `decision.replayed`, `decision.conflict` — with
`job_id`, `proposal_id` and the `correlation_id` of the CURRENT request. Only ids, actions, choices and reasons
codes: never the context, the agent's reason text or the operator's comment.
"""

from __future__ import annotations

import logging
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Mapping

from jobservice import codes
from jobservice.application.advice import (
    DEFAULT_TIMEOUT_S,
    SUPPORTED_OPERATIONS,
    AgentTimeout,
    AgentUnavailable,
    AnalysisNotSupported,
    JobNotFinished,
    SuggestionRejected,
    ask_agent,
    build_context,
    check_suggestion,
)
from jobservice.application.errors import ApplicationError, JobNotFound
from jobservice.application.ports import JobRepository
from jobservice.application.proposals import (
    CHOICES,
    Decision,
    DecisionExists,
    Proposal,
    ProposalExists,
    ProposalRepository,
)
from jobservice.application.tool import FieldError, ParamsInvalid, Tool
from jobservice.domain.job import Job

logger = logging.getLogger("jobservice.advice")

MAX_COMMENT = 1000
_OPERATOR = re.compile(r"[A-Za-z0-9._@-]{1,64}")
_DECISION_FIELDS = ("choice", "comment", "operator")


class ProposalNotFound(ApplicationError):
    code = codes.PROPOSAL_NOT_FOUND

    def __init__(self, message: str = "No proposal for this Job yet: ask for the analysis first.") -> None:
        super().__init__(message)


class DecisionConflict(ApplicationError):
    code = codes.DECISION_CONFLICT

    def __init__(self, stored: Decision) -> None:
        super().__init__("This proposal is already decided; the first decision is final.",
                         {"choice": stored.choice, "operator": stored.operator,
                          "decided_at": stored.decided_at.astimezone(timezone.utc).isoformat()})


@dataclass(frozen=True)
class Analysis:
    proposal: Proposal
    decision: Decision | None
    replayed: bool = False  # True: a stored proposal / decision was returned, nothing new was written


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class AnalysisService:
    def __init__(
        self,
        jobs: JobRepository,
        proposals: ProposalRepository,
        agent: Tool,
        *,
        clock: Callable[[], datetime] | None = None,
        new_id: Callable[[], str] | None = None,
        timeout_s: float = DEFAULT_TIMEOUT_S,
    ) -> None:
        self._jobs = jobs
        self._proposals = proposals
        self._agent = agent
        self._clock = clock or _utc_now
        self._new_id = new_id or (lambda: str(uuid.uuid4()))
        self.timeout_s = timeout_s

    # ---- request an analysis --------------------------------------------------------------------------------
    def request(self, job_id: Any, *, correlation_id: str) -> Analysis:
        job = self._finished_job(job_id)
        existing = self._proposals.proposal_for_job(job.id)
        if existing is not None:
            _event(logging.INFO, "proposal.replayed", job.id, existing.id,
                   created_by_correlation_id=existing.correlation_id)
            return Analysis(existing, self._proposals.decision_for(existing.id), replayed=True)

        context = build_context(job)
        try:
            answer = ask_agent(self._agent, context, timeout_s=self.timeout_s, correlation_id=correlation_id)
            suggestion = check_suggestion(answer, context, job.status.value)
        except SuggestionRejected as refused:
            _event(logging.WARNING, "proposal.refused", job.id, None, agent=self._agent.version,
                   reason=refused.reason, field=refused.field)
            raise
        except (AgentTimeout, AgentUnavailable) as failed:
            reason = "timeout" if isinstance(failed, AgentTimeout) else "agent_failed"
            _event(logging.WARNING, "proposal.refused", job.id, None, agent=self._agent.version, reason=reason)
            raise

        proposal = Proposal(
            id=self._new_id(), job_id=job.id, action=suggestion.action, reason=suggestion.reason,
            evidence=suggestion.evidence, confidence=suggestion.confidence, context=context,
            agent_version=self._agent.version, correlation_id=correlation_id, created_at=self._clock(),
        )
        try:
            self._proposals.add_proposal(proposal)
        except ProposalExists as lost:  # a concurrent request for the same Job stored first: both see one proposal
            _event(logging.INFO, "proposal.replayed", job.id, lost.existing.id,
                   created_by_correlation_id=lost.existing.correlation_id)
            return Analysis(lost.existing, self._proposals.decision_for(lost.existing.id), replayed=True)
        _event(logging.INFO, "proposal.created", job.id, proposal.id, action=proposal.action,
               confidence=proposal.confidence, agent=proposal.agent_version, job_status=job.status.value)
        return Analysis(proposal, None)

    def _finished_job(self, job_id: Any) -> Job:
        job = self._jobs.get(job_id) if isinstance(job_id, str) else None
        if job is None:
            raise JobNotFound()
        if job.operation not in SUPPORTED_OPERATIONS:
            raise AnalysisNotSupported(job.operation)
        if not job.is_final:
            raise JobNotFinished(job.status.value)
        return job

    # ---- read ---------------------------------------------------------------------------------------------
    def read(self, job_id: Any) -> Analysis:
        job = self._jobs.get(job_id) if isinstance(job_id, str) else None
        if job is None:
            raise JobNotFound()
        proposal = self._proposals.proposal_for_job(job.id)
        if proposal is None:
            raise ProposalNotFound()
        return Analysis(proposal, self._proposals.decision_for(proposal.id))

    # ---- decide -------------------------------------------------------------------------------------------
    def decide(self, proposal_id: Any, body: Mapping[str, Any], *, correlation_id: str) -> Analysis:
        proposal = self._proposals.get_proposal(proposal_id) if isinstance(proposal_id, str) else None
        if proposal is None:
            raise ProposalNotFound("Proposal not found.")
        choice, comment, operator = check_decision(body)

        stored = self._proposals.decision_for(proposal.id)
        if stored is None:
            decision = Decision(proposal_id=proposal.id, choice=choice, comment=comment, operator=operator,
                                decided_at=self._clock(), correlation_id=correlation_id)
            try:
                self._proposals.add_decision(decision)
                _event(logging.INFO, "decision.recorded", proposal.job_id, proposal.id, choice=choice,
                       operator=operator, action=proposal.action)
                return Analysis(proposal, decision)
            except DecisionExists as lost:  # another operator decided between our read and our write
                stored = lost.existing
        if (stored.choice, stored.comment) == (choice, comment):  # a repeat (e.g. the answer was lost)
            _event(logging.INFO, "decision.replayed", proposal.job_id, proposal.id, choice=stored.choice,
                   decided_by_correlation_id=stored.correlation_id)
            return Analysis(proposal, stored, replayed=True)
        _event(logging.WARNING, "decision.conflict", proposal.job_id, proposal.id, choice=stored.choice,
               attempted_choice=choice, operator=operator)
        raise DecisionConflict(stored)


def _event(level: int, event: str, job_id: str, proposal_id: str | None, **fields: Any) -> None:
    """One structured record (item 8.6). correlation_id = the current request (added by the log filter)."""
    extra = {"event": event, "job_id": job_id, "proposal_id": proposal_id, **fields}
    reason = f" {fields['reason']}" if fields.get("reason") else ""
    logger.log(level, "%s job %s%s", event, job_id, reason, extra=extra)


def check_decision(body: Any) -> tuple[str, str, str]:
    """All wrong fields at once, like ParamsInvalid for Jobs (422 VALIDATION_ERROR)."""
    if not isinstance(body, Mapping):
        raise ParamsInvalid([FieldError("body", codes.FIELD_TYPE, "The body must be a JSON object.", None)])
    errors: list[FieldError] = []
    for name in sorted(set(body) - set(_DECISION_FIELDS)):
        errors.append(FieldError(str(name), codes.UNKNOWN_FIELD, "Unknown field.", None))

    choice = body.get("choice")
    if choice is None:
        errors.append(FieldError("choice", codes.FIELD_REQUIRED, "Choose accept or reject.", None))
    elif choice not in CHOICES:
        errors.append(FieldError("choice", codes.VALUE_OUT_OF_RANGE, "Must be accept or reject.", choice))

    comment = body.get("comment")
    if comment is None or (isinstance(comment, str) and not comment.strip()):
        errors.append(FieldError("comment", codes.FIELD_REQUIRED, "Explain the decision in a short comment.", comment))
    elif not isinstance(comment, str):
        errors.append(FieldError("comment", codes.FIELD_TYPE, "Must be a string.", None))
    elif len(comment) > MAX_COMMENT:
        errors.append(FieldError("comment", codes.VALUE_OUT_OF_RANGE, f"At most {MAX_COMMENT} characters.", None))

    operator = body.get("operator")
    if operator is None:
        errors.append(FieldError("operator", codes.FIELD_REQUIRED, "Who decides (a label, e.g. OP-17).", None))
    elif not isinstance(operator, str) or not _OPERATOR.fullmatch(operator):
        errors.append(FieldError("operator", codes.FIELD_TYPE,
                                 "1–64 characters: letters, digits, . _ @ -", None))
    if errors:
        raise ParamsInvalid(errors)
    return choice, comment.strip(), operator
