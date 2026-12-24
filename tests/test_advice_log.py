"""Item 8.6: the log of the advice — analysis and decision as separate requests about one Job and one proposal,
a refused answer with its reason, and nothing secret or personal in it.

`service_log` attaches the service's own handler (JSON formatter + context filter + secret masking).
"""

from __future__ import annotations

import pytest

from api_client import ApiClient
from helpers import TIMEOUT, ScriptedWeather
from jobservice.application.observability import forget_secrets
from jobservice.bootstrap import build_app
from jobservice.server import protect_secrets
from jobservice.tools.mock_advisor import MockAdvisorTool

SECRET = "p8-artificial-secret-5c1e9b"
PRIVATE_COMMENT = "Called Mrs Example at +7 900 000-00-00 about her trip"


@pytest.fixture
def advice(db_path):
    protect_secrets({"OWM_API_KEY": SECRET})
    weather, agent = ScriptedWeather(), MockAdvisorTool()
    weather.next = TIMEOUT
    yield ApiClient(build_app(db_path, weather=weather, agent=agent, agent_timeout_s=1)), agent
    agent.release()
    forget_secrets()


def by_event(lines, event):
    return [line for line in lines if line.get("event") == event]


def test_analysis_and_decision_have_their_own_correlation_ids_and_share_job_and_proposal(advice, service_log):
    api, _ = advice
    job_id = api.create("get_weather", {"city": "Addis Ababa"}).json["id"]
    proposal_id = api.request("POST", f"/jobs/{job_id}/analysis", content_type=None,
                              headers={"X-Correlation-Id": "p8-analysis"}).json["proposal"]["id"]
    api.request("POST", f"/proposals/{proposal_id}/decision", headers={"X-Correlation-Id": "p8-decision"},
                json_body={"choice": "accept", "comment": PRIVATE_COMMENT, "operator": "OP-17"})
    lines = service_log()

    created = by_event(lines, "proposal.created")
    recorded = by_event(lines, "decision.recorded")
    assert len(created) == len(recorded) == 1
    assert (created[0]["correlation_id"], created[0]["job_id"], created[0]["proposal_id"]) == (
        "p8-analysis", job_id, proposal_id)
    assert (recorded[0]["correlation_id"], recorded[0]["job_id"], recorded[0]["proposal_id"]) == (
        "p8-decision", job_id, proposal_id)
    assert created[0]["action"] == "check_provider_status" and recorded[0]["choice"] == "accept"

    # the access log of both requests carries the same two ids
    http = {line["correlation_id"]: line for line in by_event(lines, "http.request")}
    for corr in ("p8-analysis", "p8-decision"):
        assert (http[corr]["job_id"], http[corr]["proposal_id"]) == (job_id, proposal_id)


def test_a_refused_answer_is_logged_with_its_reason_and_nothing_is_stored(advice, service_log):
    api, agent = advice
    job_id = api.create("get_weather", {"city": "Addis Ababa"}).json["id"]
    agent.script({"action": "check_provider_status", "reason": "x", "confidence": 0.8,
                  "evidence": [{"field": "error.code", "value": "PROVIDER_TIMEOUT"}]})
    api.request("POST", f"/jobs/{job_id}/analysis", content_type=None, headers={"X-Correlation-Id": "p8-refused"})
    refused = by_event(service_log(), "proposal.refused")
    assert len(refused) == 1
    line = refused[0]
    assert (line["level"], line["correlation_id"], line["job_id"]) == ("WARNING", "p8-refused", job_id)
    assert (line["reason"], line["field"], line["agent"]) == ("evidence_not_in_context", "evidence[0]",
                                                              "mock-advisor/1")
    assert line["proposal_id"] is None
    assert "PROVIDER_TIMEOUT" not in service_log.raw()  # the agent's invented value is not repeated either


def test_timeouts_repeats_and_conflicts_are_logged(advice, service_log):
    api, agent = advice
    job_id = api.create("get_weather", {"city": "Addis Ababa"}).json["id"]
    agent.script("hang")
    api.request("POST", f"/jobs/{job_id}/analysis", content_type=None)
    agent.release()
    proposal_id = api.request("POST", f"/jobs/{job_id}/analysis", content_type=None).json["proposal"]["id"]
    api.request("POST", f"/jobs/{job_id}/analysis", content_type=None)
    body = {"choice": "accept", "comment": "Will check.", "operator": "OP-1"}
    for _ in range(2):
        api.request("POST", f"/proposals/{proposal_id}/decision", json_body=body)
    api.request("POST", f"/proposals/{proposal_id}/decision", json_body={**body, "choice": "reject"})
    lines = service_log()
    assert [line["reason"] for line in by_event(lines, "proposal.refused")] == ["timeout"]
    assert len(by_event(lines, "proposal.replayed")) == 1
    assert len(by_event(lines, "decision.replayed")) == 1
    conflict = by_event(lines, "decision.conflict")
    assert len(conflict) == 1 and (conflict[0]["choice"], conflict[0]["attempted_choice"]) == ("accept", "reject")


def test_no_secret_no_comment_no_reason_text_and_no_context_in_the_log(advice, service_log):
    api, _ = advice
    city = f"Addis Ababa {SECRET}"  # a secret that slipped into a parameter
    job_id = api.create("get_weather", {"city": city}).json["id"]
    analysis = api.request("POST", f"/jobs/{job_id}/analysis", content_type=None).json
    api.request("POST", f"/proposals/{analysis['proposal']['id']}/decision",
                json_body={"choice": "reject", "comment": PRIVATE_COMMENT, "operator": "OP-17"})
    raw = service_log.raw()
    assert SECRET not in raw
    assert PRIVATE_COMMENT not in raw and "Mrs Example" not in raw
    assert analysis["proposal"]["reason"] not in raw
    assert "params.city" not in analysis["proposal"]["context"]  # the secret never reached the agent
    assert "Addis Ababa" not in raw  # parameters are never logged
