"""Storage port for the operator advice (Practice 8, item 8.4; docs/advice-contract.md section 5).

Two records, kept apart on purpose:
  * `Proposal` — the agent's CHECKED answer and the context it saw; one per Job (the Job has one attempt);
  * `Decision` — the operator's choice, comment, label and the server time; one per proposal, the first is final.
Both are written once and never updated. The uniqueness is the database's job (UNIQUE constraints), so two
concurrent writers cannot both win: the loser gets `ProposalExists` / `DecisionExists` carrying the winner.

Implemented by the three Job repositories (memory, SQLite, PostgreSQL) — one object serves both ports.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping, Protocol

ACCEPT = "accept"
REJECT = "reject"
CHOICES = (ACCEPT, REJECT)


@dataclass(frozen=True)
class Proposal:
    id: str
    job_id: str
    action: str
    reason: str
    evidence: tuple[tuple[str, Any], ...]
    confidence: float
    context: Mapping[str, Any]  # exactly what the agent saw
    agent_version: str
    correlation_id: str
    created_at: datetime

    def evidence_list(self) -> list[dict[str, Any]]:
        return [{"field": f, "value": v} for f, v in self.evidence]


@dataclass(frozen=True)
class Decision:
    proposal_id: str
    choice: str  # ACCEPT | REJECT
    comment: str
    operator: str
    decided_at: datetime  # server time of the first write
    correlation_id: str


class ProposalExists(Exception):
    """Another request stored the proposal for this Job first."""

    def __init__(self, existing: Proposal) -> None:
        super().__init__(f"Job {existing.job_id} already has proposal {existing.id}")
        self.existing = existing


class DecisionExists(Exception):
    """Another request stored the decision for this proposal first."""

    def __init__(self, existing: Decision) -> None:
        super().__init__(f"Proposal {existing.proposal_id} is already decided")
        self.existing = existing


class ProposalRepository(Protocol):
    def add_proposal(self, proposal: Proposal) -> None:
        """Store a new proposal. Raises ProposalExists(winner) if the Job already has one."""
        ...

    def proposal_for_job(self, job_id: str) -> Proposal | None: ...

    def get_proposal(self, proposal_id: str) -> Proposal | None: ...

    def add_decision(self, decision: Decision) -> None:
        """Store the decision. Raises DecisionExists(winner) if the proposal is already decided."""
        ...

    def decision_for(self, proposal_id: str) -> Decision | None: ...
