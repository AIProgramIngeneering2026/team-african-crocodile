"""What the agent may see, how it is asked, and how its answer is checked (Practice 8, item 8.3).

docs/advice-contract.md is the contract; docs/advice-plan.md the boundaries. Three steps, all pure code:

  * `build_context(job)` — the ONLY data the agent gets: the allowlisted fields of one finished Job, flat
    (`"error.code": "CITY_NOT_FOUND"`), with every string that contains a registered secret dropped;
  * `ask_agent(agent, context, timeout_s=…)` — calls the agent through the Tool contract in a worker thread and
    stops waiting after the timeout (`AgentTimeout`); a crash or a failed ToolResult is `AgentUnavailable`;
  * `check_suggestion(answer, context, status)` — the answer is untrusted data: exact fields, closed action list,
    action that fits the Job status, non-empty reason, facts that equal the context, confidence 0…1. Anything that
    tries to decide for the operator or to change the Job is refused (`SuggestionRejected`).

Nothing here stores anything or touches the Job: a refused answer leaves no trace but a log record.
"""

from __future__ import annotations

import math
import threading
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Mapping

from jobservice import codes
from jobservice.application.errors import ApplicationError
from jobservice.application.observability import redact
from jobservice.application.tool import Tool, ToolContext, ToolResult
from jobservice.domain.job import Job, JobStatus

SUPPORTED_OPERATIONS = ("get_weather",)

# The allowlist: Job field path -> how to read it. Nothing outside this table ever reaches the agent.
CONTEXT_FIELDS: tuple[str, ...] = (
    "operation",
    "status",
    "params.city",
    "params.country",
    "params.units",
    "error.code",
    "error.details.cause",
    "error.details.attempts",
    "error.details.retry_after_s",
    "error.details.field",
    "result.city_name",
    "result.country",
    "result.units",
    "result.temperature",
)

# Closed list of suggestions -> the Job statuses each one fits (docs/advice-contract.md, section 2).
ACTIONS: Mapping[str, frozenset[str]] = MappingProxyType({
    "no_action": frozenset({JobStatus.DONE.value}),
    "verify_city": frozenset({JobStatus.DONE.value}),
    "retry_later": frozenset({JobStatus.ERROR.value}),
    "check_provider_status": frozenset({JobStatus.ERROR.value}),
    "fix_city_name": frozenset({JobStatus.ERROR.value}),
    "check_configuration": frozenset({JobStatus.ERROR.value}),
    "escalate_to_provider": frozenset({JobStatus.ERROR.value}),
    "report_internal_error": frozenset({JobStatus.ERROR.value}),
})

ANSWER_FIELDS = frozenset({"action", "reason", "evidence", "confidence"})
# Fields with which an answer would decide for the operator or change state: never accepted from an agent.
FORBIDDEN_FIELDS = frozenset({
    "decision", "operator_decision", "choice", "comment", "operator", "accepted", "approved", "auto_approve",
    "status", "job_status", "proposal_status", "result", "error",
})
MAX_REASON = 500
MAX_EVIDENCE = 10
DEFAULT_TIMEOUT_S = 5.0


# ---- errors: raised before anything is stored -------------------------------------------------------------
class AnalysisNotSupported(ApplicationError):
    code = codes.ANALYSIS_NOT_SUPPORTED

    def __init__(self, operation: str) -> None:
        super().__init__(f"Jobs of operation '{operation}' cannot be analysed.",
                         {"operation": operation, "supported_operations": list(SUPPORTED_OPERATIONS)})


class JobNotFinished(ApplicationError):
    code = codes.JOB_NOT_FINISHED

    def __init__(self, status: str) -> None:
        super().__init__("The Job has not finished yet; ask for the analysis when it is done or failed.",
                         {"status": status})


class AgentTimeout(ApplicationError):
    code = codes.AGENT_TIMEOUT

    def __init__(self, timeout_s: float) -> None:
        super().__init__("The advisor did not answer in time. Nothing was saved; ask again later.",
                         {"timeout_s": timeout_s})


class AgentUnavailable(ApplicationError):
    code = codes.AGENT_UNAVAILABLE

    def __init__(self) -> None:
        super().__init__("The advisor failed. Nothing was saved; ask again later.")


class SuggestionRejected(ApplicationError):
    """The agent's answer broke the contract. -> 502 AGENT_RESPONSE_INVALID; nothing is stored."""

    code = codes.AGENT_RESPONSE_INVALID

    def __init__(self, reason: str, field: str | None, explanation: str) -> None:
        super().__init__(f"The advisor's answer was refused: {explanation} Nothing was saved; ask again later.",
                         {"reason": reason, "field": field})
        self.reason = reason
        self.field = field


# ---- the checked suggestion ---------------------------------------------------------------------------------
@dataclass(frozen=True)
class Suggestion:
    action: str
    reason: str
    evidence: tuple[tuple[str, Any], ...]  # (field, value), each equal to the context
    confidence: float

    def evidence_list(self) -> list[dict[str, Any]]:
        return [{"field": field, "value": value} for field, value in self.evidence]


# ---- 1. context --------------------------------------------------------------------------------------------
def _read(job: Job, path: str) -> Any:
    head, _, rest = path.partition(".")
    if head == "operation":
        return job.operation
    if head == "status":
        return job.status.value
    if head == "params":
        source: Any = job.params
    elif head == "result":
        source = job.result
    elif head == "error":
        if job.error is None:
            return None
        source = {"code": job.error.code, "details": job.error.details}
    else:  # pragma: no cover — CONTEXT_FIELDS is fixed above
        return None
    for part in rest.split("."):
        if not isinstance(source, Mapping) or part not in source:
            return None
        source = source[part]
    return source


def _scalar(value: Any) -> bool:
    if isinstance(value, bool) or isinstance(value, str):
        return True
    if isinstance(value, (int, float)):
        return math.isfinite(value)
    return False


def build_context(job: Job) -> dict[str, Any]:
    """The allowlisted fields of the Job that exist and are plain JSON scalars. Secrets are dropped."""
    context: dict[str, Any] = {}
    for path in CONTEXT_FIELDS:
        value = _read(job, path)
        if value is None or not _scalar(value):
            continue
        if isinstance(value, str) and redact(value) != value:  # contains a registered secret: never sent
            continue
        context[path] = value
    return context


# ---- 2. asking the agent -----------------------------------------------------------------------------------
def ask_agent(agent: Tool, context: Mapping[str, Any], *, timeout_s: float, correlation_id: str) -> Any:
    """The agent's raw answer, or AgentTimeout / AgentUnavailable. The answer is NOT checked here."""
    box: dict[str, Any] = {}

    def call() -> None:
        try:
            checked = agent.validate(dict(context))
            box["result"] = agent.execute(dict(checked), ToolContext(correlation_id, timeout_s))
        except Exception as exc:  # noqa: BLE001 — any failure of the agent is "unavailable", never a crash of ours
            box["error"] = exc

    worker = threading.Thread(target=call, name="advisor", daemon=True)  # a hung agent cannot keep the process
    worker.start()
    worker.join(timeout_s)
    if worker.is_alive():
        raise AgentTimeout(timeout_s)
    outcome = box.get("result")
    if "error" in box or not isinstance(outcome, ToolResult) or not outcome.ok:
        raise AgentUnavailable()
    return dict(outcome.data or {})


# ---- 3. checking the answer --------------------------------------------------------------------------------
def _same_value(a: Any, b: Any) -> bool:
    """Equal value AND type: "2" is not 2, True is not 1."""
    return type(a) is type(b) and a == b


def check_suggestion(answer: Any, context: Mapping[str, Any], status: str) -> Suggestion:
    if not isinstance(answer, Mapping):
        raise SuggestionRejected("not_an_object", None, "it is not a JSON object.")
    forbidden = sorted(k for k in answer if k in FORBIDDEN_FIELDS)
    if forbidden:
        raise SuggestionRejected("forbidden_field", forbidden[0],
                                 "an advisor may not decide for the operator or change the Job.")
    unknown = sorted(str(k) for k in answer if k not in ANSWER_FIELDS)
    if unknown:
        raise SuggestionRejected("unknown_field", unknown[0], "it has a field the contract does not know.")
    missing = sorted(ANSWER_FIELDS - set(answer))
    if missing:
        raise SuggestionRejected("missing_field", missing[0], "a required field is missing.")

    action = answer["action"]
    if not isinstance(action, str) or action not in ACTIONS:
        raise SuggestionRejected("action_not_allowed", "action", "the action is not in the closed list.")
    if status not in ACTIONS[action]:
        raise SuggestionRejected("action_not_for_status", "action",
                                 f"the action does not fit a Job in status '{status}'.")

    reason = answer["reason"]
    if not isinstance(reason, str) or not reason.strip():
        raise SuggestionRejected("reason_empty", "reason", "the reason is empty.")
    if len(reason) > MAX_REASON:
        raise SuggestionRejected("reason_too_long", "reason", f"the reason is longer than {MAX_REASON} characters.")

    evidence = answer["evidence"]
    if not isinstance(evidence, list) or not evidence:
        raise SuggestionRejected("evidence_empty", "evidence", "at least one fact from the Job is needed.")
    if len(evidence) > MAX_EVIDENCE:
        raise SuggestionRejected("evidence_malformed", "evidence", f"more than {MAX_EVIDENCE} facts.")
    facts: list[tuple[str, Any]] = []
    for i, item in enumerate(evidence):
        where = f"evidence[{i}]"
        if not isinstance(item, Mapping) or set(item) != {"field", "value"} or not isinstance(item["field"], str):
            raise SuggestionRejected("evidence_malformed", where, "a fact must be {field, value}.")
        field, value = item["field"], item["value"]
        if field not in context or not _same_value(context[field], value):
            raise SuggestionRejected("evidence_not_in_context", where,
                                     "a fact does not match the data of the Job.")
        facts.append((field, value))

    confidence = answer["confidence"]
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        raise SuggestionRejected("confidence_type", "confidence", "confidence must be a number.")
    if not math.isfinite(confidence) or not 0 <= confidence <= 1:
        raise SuggestionRejected("confidence_out_of_range", "confidence", "confidence must be between 0 and 1.")

    return Suggestion(action=action, reason=reason.strip(), evidence=tuple(facts), confidence=float(confidence))
