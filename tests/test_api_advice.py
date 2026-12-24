"""Item 8.4: the advice through the HTTP API — request, read, decide — on a migrated SQLite file (build_app).

Every response is also checked against openapi.yaml (tests/api_client.py). The weather provider is a stub:
the scenarios with the real adapter and the fake OpenWeatherMap are in tests/integration/test_advice_scenarios.py.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from api_client import TITLE, ApiClient
from helpers import ADDIS, TIMEOUT, ScriptedWeather
from jobservice import codes
from jobservice.bootstrap import build_app
from jobservice.tools.mock_advisor import MockAdvisorTool

@pytest.fixture
def weather() -> ScriptedWeather:
    return ScriptedWeather()


@pytest.fixture
def agent() -> MockAdvisorTool:
    a = MockAdvisorTool()
    yield a
    a.release()


@pytest.fixture
def api(db_path, weather, agent) -> ApiClient:
    return ApiClient(build_app(db_path, weather=weather, agent=agent, agent_timeout_s=0.5))


def weather_job(api, weather, outcome=TIMEOUT, city="Addis Ababa") -> str:
    weather.next = outcome
    return api.create("get_weather", {"city": city}).json["id"]


def analyse(api, job_id, **kw):
    return api.request("POST", f"/jobs/{job_id}/analysis", content_type=None, **kw)


def decide(api, proposal_id, choice="accept", comment="I will check the provider's status page.", **kw):
    body = {"choice": choice, "comment": comment, "operator": "OP-17"}
    return api.request("POST", f"/proposals/{proposal_id}/decision", json_body=body, **kw)


# ---- request and read ---------------------------------------------------------------------------------------
def test_a_failed_job_gets_a_pending_proposal_with_facts_of_the_job(api, weather):
    job_id = weather_job(api, weather)
    r = analyse(api, job_id)
    assert r.status == 201
    proposal = r.json["proposal"]
    assert (proposal["job_id"], proposal["status"], proposal["action"]) == (job_id, "pending", "check_provider_status")
    assert {"field": "error.code", "value": "WEATHER_SERVICE_UNAVAILABLE"} in proposal["evidence"]
    assert proposal["context"]["error.details.cause"] == "read_timeout" and proposal["agent"] == "mock-advisor/1"
    assert r.json["decision"] is None


def test_a_done_job_gets_a_proposal_too(api, weather):
    job_id = weather_job(api, weather, ADDIS)
    r = analyse(api, job_id)
    assert r.status == 201 and r.json["proposal"]["action"] == "no_action"


def test_the_proposal_can_be_read_by_the_job_id_and_reading_a_job_does_not_analyse(api, weather, agent):
    job_id = weather_job(api, weather)
    api.get(job_id)
    assert agent.calls == 0
    assert api.request("GET", f"/jobs/{job_id}/analysis").json["error"]["code"] == codes.PROPOSAL_NOT_FOUND
    created = analyse(api, job_id).json
    assert api.request("GET", f"/jobs/{job_id}/analysis").json == created


def test_asking_again_returns_the_stored_proposal_without_calling_the_agent(api, weather, agent):
    job_id = weather_job(api, weather)
    first = analyse(api, job_id)
    again = analyse(api, job_id)
    assert again.status == 200 and again.header("Idempotent-Replayed") == "true"
    assert again.json == first.json and agent.calls == 1


@pytest.mark.parametrize("job_id", ["no-such-job", "3f1c2d3e-4b5a-4c7d-8e9f-0a1b2c3d4e5f"])
def test_unknown_job_is_404_and_the_agent_is_not_called(api, agent, job_id):
    for r in (analyse(api, job_id), api.request("GET", f"/jobs/{job_id}/analysis")):
        assert r.status == 404 and r.json["error"]["code"] == codes.JOB_NOT_FOUND
    assert agent.calls == 0


def test_other_operations_are_not_analysed(api, agent):
    job_id = api.create("transform_text", TITLE).json["id"]
    r = analyse(api, job_id)
    assert r.status == 422 and r.json["error"]["code"] == codes.ANALYSIS_NOT_SUPPORTED
    assert agent.calls == 0


def test_a_refused_answer_is_502_and_nothing_is_stored(api, weather, agent):
    job_id = weather_job(api, weather)
    agent.script({"action": "restart_job", "reason": "x",
                  "evidence": [{"field": "error.code", "value": "WEATHER_SERVICE_UNAVAILABLE"}], "confidence": 0.5})
    r = analyse(api, job_id)
    assert r.status == 502 and r.json["error"]["code"] == codes.AGENT_RESPONSE_INVALID
    assert r.json["error"]["details"] == {"reason": "action_not_allowed", "field": "action"}
    assert api.request("GET", f"/jobs/{job_id}/analysis").status == 404


def test_a_hanging_agent_is_504(api, weather, agent):
    job_id = weather_job(api, weather)
    agent.script("hang")
    r = analyse(api, job_id)
    assert r.status == 504 and r.json["error"]["code"] == codes.AGENT_TIMEOUT
    assert r.json["error"]["details"] == {"timeout_s": 0.5}


def test_a_crashing_agent_is_502_unavailable(api, weather, agent):
    job_id = weather_job(api, weather)
    agent.script("crash")
    r = analyse(api, job_id)
    assert r.status == 502 and r.json["error"]["code"] == codes.AGENT_UNAVAILABLE


# ---- decide -------------------------------------------------------------------------------------------------
@pytest.fixture
def proposal_id(api, weather) -> str:
    return analyse(api, weather_job(api, weather)).json["proposal"]["id"]


def test_accepting_stores_the_decision_with_the_server_time(api, proposal_id):
    r = decide(api, proposal_id)
    assert r.status == 201
    assert r.json["proposal"]["status"] == "accepted"
    d = r.json["decision"]
    assert (d["choice"], d["comment"], d["operator"]) == ("accept", "I will check the provider's status page.", "OP-17")
    assert d["decided_at"].endswith("Z")


def test_rejecting_is_stored_as_rejected(api, proposal_id):
    r = decide(api, proposal_id, "reject", "The provider page is green; the client used a wrong city.")
    assert r.status == 201 and r.json["proposal"]["status"] == "rejected"


def test_the_same_decision_again_returns_the_stored_one(api, proposal_id):
    first = decide(api, proposal_id)
    again = decide(api, proposal_id)
    assert again.status == 200 and again.header("Idempotent-Replayed") == "true"
    assert again.json == first.json


@pytest.mark.parametrize("choice, comment", [("reject", "I will check the provider's status page."),
                                             ("accept", "Another comment.")])
def test_another_decision_after_the_first_is_a_conflict(api, proposal_id, choice, comment):
    first = decide(api, proposal_id)
    r = decide(api, proposal_id, choice, comment)
    assert r.status == 409 and r.json["error"]["code"] == codes.DECISION_CONFLICT
    assert r.json["error"]["details"]["choice"] == "accept"
    assert api.request("GET", f"/jobs/{first.json['proposal']['job_id']}/analysis").json == first.json


def test_no_decision_without_a_proposal(api):
    r = decide(api, "3f1c2d3e-4b5a-4c7d-8e9f-0a1b2c3d4e5f")
    assert r.status == 404 and r.json["error"]["code"] == codes.PROPOSAL_NOT_FOUND


@pytest.mark.parametrize("body, fields", [
    ({}, {"choice", "comment", "operator"}),
    ({"choice": "maybe", "comment": "x", "operator": "OP-1"}, {"choice"}),
    ({"choice": "accept", "comment": "   ", "operator": "OP-1"}, {"comment"}),
    ({"choice": "accept", "comment": 5, "operator": "OP-1"}, {"comment"}),
    ({"choice": "accept", "comment": "x" * 1001, "operator": "OP-1"}, {"comment"}),
    ({"choice": "accept", "comment": "x", "operator": "a b"}, {"operator"}),
    ({"choice": "accept", "comment": "x", "operator": "OP-1", "decided_at": "2020-01-01T00:00:00Z"}, {"decided_at"}),
])
def test_a_wrong_decision_lists_every_wrong_field(api, proposal_id, body, fields):
    r = api.request("POST", f"/proposals/{proposal_id}/decision", json_body=body)
    assert r.status == 422 and r.json["error"]["code"] == codes.VALIDATION_ERROR
    assert {f["field"] for f in r.json["error"]["details"]["fields"]} == fields


def test_a_decision_needs_a_json_object(api, proposal_id):
    assert api.request("POST", f"/proposals/{proposal_id}/decision", raw=b"[1]").status == 400
    r = api.request("POST", f"/proposals/{proposal_id}/decision", raw=b"{}", content_type="text/plain")
    assert r.status == 415


def test_old_routes_are_unchanged(api, weather):
    job_id = weather_job(api, weather)
    before = api.get(job_id).json
    analyse(api, job_id)
    assert api.get(job_id).json == before
    assert set(before) == {"id", "operation", "params", "status", "result", "error", "tool_version",
                           "correlation_id", "created_at", "started_at", "finished_at"}
