"""Item 8.4: proposals and decisions are stored once, apart, and races are decided by the database.

The `repo` fixture runs every test on InMemoryJobRepository, SqliteJobRepository and — with
JOBSERVICE_TEST_DATABASE_URL — PostgresJobRepository (migration 0003).
"""

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone

import pytest

from helpers import new_job
from jobservice.application.proposals import Decision, DecisionExists, Proposal, ProposalExists

T0 = datetime(2026, 12, 24, 12, 0, 0, 123000, tzinfo=timezone.utc)


def proposal(job_id: str, pid: str = "p-1", **changes) -> Proposal:
    values = dict(id=pid, job_id=job_id, action="check_provider_status", reason="No answer in time.",
                  evidence=(("error.code", "WEATHER_SERVICE_UNAVAILABLE"), ("error.details.attempts", 2)),
                  confidence=0.8, context={"status": "error", "error.code": "WEATHER_SERVICE_UNAVAILABLE",
                                           "error.details.attempts": 2, "params.city": "Café Ü", "flag": True},
                  agent_version="mock-advisor/1", correlation_id="corr-analysis", created_at=T0)
    values.update(changes)
    return Proposal(**values)


def decision(pid: str = "p-1", choice: str = "accept", comment: str = "Will check.", **changes) -> Decision:
    values = dict(proposal_id=pid, choice=choice, comment=comment, operator="OP-17",
                  decided_at=T0 + timedelta(seconds=5), correlation_id="corr-decision")
    values.update(changes)
    return Decision(**values)


@pytest.fixture
def finished_job(repo):
    job = new_job(("start", "fail"))
    repo.add(job)
    return job


def test_a_proposal_comes_back_exactly_as_stored(repo, finished_job):
    stored = proposal(finished_job.id)
    repo.add_proposal(stored)
    assert repo.proposal_for_job(finished_job.id) == stored
    assert repo.get_proposal("p-1") == stored
    back = repo.get_proposal("p-1")
    assert type(back.confidence) is float and back.created_at == T0 and back.created_at.tzinfo is not None
    assert dict(back.evidence)["error.details.attempts"] == 2 and back.context["flag"] is True


def test_nothing_is_found_before_it_is_stored(repo, finished_job):
    assert repo.proposal_for_job(finished_job.id) is None
    assert repo.get_proposal("p-1") is None
    assert repo.decision_for("p-1") is None


def test_one_proposal_per_job_the_second_gets_the_first(repo, finished_job):
    repo.add_proposal(proposal(finished_job.id))
    with pytest.raises(ProposalExists) as exists:
        repo.add_proposal(proposal(finished_job.id, pid="p-2", action="retry_later"))
    assert exists.value.existing.id == "p-1" and exists.value.existing.action == "check_provider_status"
    assert repo.get_proposal("p-2") is None


def test_a_proposal_needs_an_existing_job(repo):
    with pytest.raises(LookupError):
        repo.add_proposal(proposal("no-such-job"))


def test_a_decision_comes_back_and_the_first_is_final(repo, finished_job):
    repo.add_proposal(proposal(finished_job.id))
    repo.add_decision(decision())
    assert repo.decision_for("p-1") == decision()
    with pytest.raises(DecisionExists) as exists:
        repo.add_decision(decision(choice="reject", comment="No.", decided_at=T0 + timedelta(minutes=5)))
    assert exists.value.existing == decision()  # the winner, with its original time
    assert repo.decision_for("p-1").choice == "accept"


def test_a_decision_needs_an_existing_proposal(repo):
    with pytest.raises(LookupError):
        repo.add_decision(decision("no-such-proposal"))


def test_storing_advice_does_not_touch_the_job(repo, finished_job):
    before, history = repo.get(finished_job.id), repo.history(finished_job.id)
    repo.add_proposal(proposal(finished_job.id))
    repo.add_decision(decision())
    after = repo.get(finished_job.id)
    assert (after.status, after.error, after.result, after.finished_at) == (
        before.status, before.error, before.result, before.finished_at)
    assert repo.history(finished_job.id) == history


def race(n: int, act):
    """Run `act(i)` in n threads released together; return what each returned or raised."""
    barrier, results = threading.Barrier(n), [None] * n

    def run(i):
        barrier.wait()
        try:
            results[i] = act(i)
        except Exception as exc:  # noqa: BLE001
            results[i] = exc

    threads = [threading.Thread(target=run, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    return results


def test_concurrent_proposals_for_one_job_one_wins_all_see_it(repo, finished_job):
    results = race(8, lambda i: repo.add_proposal(proposal(finished_job.id, pid=f"p-{i}")))
    winners = [i for i, r in enumerate(results) if r is None]
    assert len(winners) == 1
    losers = [r for r in results if r is not None]
    assert all(isinstance(r, ProposalExists) and r.existing.id == f"p-{winners[0]}" for r in losers)


def test_concurrent_opposite_decisions_one_wins(repo, finished_job):
    repo.add_proposal(proposal(finished_job.id))
    choices = ["accept", "reject"] * 4
    results = race(8, lambda i: repo.add_decision(decision(choice=choices[i], comment=f"c{i}")))
    winners = [i for i, r in enumerate(results) if r is None]
    assert len(winners) == 1
    stored = repo.decision_for("p-1")
    assert stored.comment == f"c{winners[0]}"
    assert all(isinstance(r, DecisionExists) and r.existing == stored for r in results if r is not None)
