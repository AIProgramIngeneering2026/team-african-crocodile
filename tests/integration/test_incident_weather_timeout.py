"""Item 7.6: reproduction of the incident in docs/incidents/2026-12-weather-timeout.md.

The external dependency (the P6 fake OpenWeatherMap) first drops the connection, then hangs. The test checks what
the investigation relies on: one creating request, one correlation id across the HTTP layer, the Dispatcher and the
adapter, the job_id on every record, the attempts and their outcomes, the final error code, no key in the log —
and it prints the safe log fragment used in the report:

    PYTHONPATH=src python -m pytest tests/integration/test_incident_weather_timeout.py -s -o addopts=""
"""

from __future__ import annotations

import json

from fake_openweathermap import drop, hang
from jobservice import codes

CREATE_ID, STATUS_ID = "incident-7-6", "incident-7-6-status"
READ_TIMEOUT_S = 1.0  # production: 10 s (docs/openweathermap.md); shortened so the test takes ~1.5 s


def reproduce(weather_service, fake_owm):
    fake_owm.script(drop(), hang(30))  # attempt 1: the connection is cut; attempt 2 (the retry): no answer
    api = weather_service(read_timeout_s=READ_TIMEOUT_S)
    created = api.create("get_weather", {"city": "Addis Ababa"}, key="incident-7-6",
                         headers={"X-Correlation-Id": CREATE_ID})
    status = api.get(created.json["id"], headers={"X-Correlation-Id": STATUS_ID})
    return created, status


def test_the_incident_is_reproduced_and_the_log_tells_its_story(weather_service, fake_owm, owm_key, service_log):
    # Act
    created, status = reproduce(weather_service, fake_owm)
    records = service_log()
    job_id = created.json["id"]
    print("\n--- Job error ---\n" + json.dumps(created.json["error"], ensure_ascii=False))
    print("--- log fragment of the incident (safe to publish) ---")
    for line in service_log.raw().splitlines():
        print(line)

    # Assert 1 — the Job outcome the user sees
    assert created.status == 201 and created.json["status"] == "error"
    error = created.json["error"]
    assert error["code"] == codes.WEATHER_SERVICE_UNAVAILABLE
    assert (error["details"]["cause"], error["details"]["attempts"]) == ("read_timeout", 2)
    assert status.status == 200 and status.json == created.json

    # Assert 2 — the records of the creating request share its correlation id and carry the job_id
    creating = [r for r in records if r.get("correlation_id") == CREATE_ID]
    assert [r.get("event") or r["message"].split(",")[0] for r in creating] == [
        "job.created", "job.started", "OpenWeatherMap call", "OpenWeatherMap call", "job.finished", "http.request"]
    assert all(r["job_id"] == job_id for r in creating)
    calls = [r for r in creating if r["logger"] == "jobservice.weather"]
    assert [(r["attempt"], r["outcome"]) for r in calls] == [(1, "connection_error"), (2, "read_timeout")]
    finished = next(r for r in creating if r.get("event") == "job.finished")
    assert (finished["outcome"], finished["error_code"]) == ("error", codes.WEATHER_SERVICE_UNAVAILABLE)

    # Assert 3 — the status request is a different request about the same Job
    later = [r for r in records if r.get("correlation_id") == STATUS_ID]
    assert len(later) == 1 and later[0]["job_id"] == job_id and later[0]["status"] == 200

    # Assert 4 — the key never reaches the log; the endpoint is logged without `appid`
    assert owm_key not in service_log.raw() and "appid" not in service_log.raw()


def test_what_our_log_cannot_tell_the_provider_did_receive_both_requests(weather_service, fake_owm, service_log):
    """The limit of the log, shown on the fake's side: `connection_error` and `read_timeout` are OUR view.
    The provider received the request both times — our log alone cannot establish that (or refute it)."""
    reproduce(weather_service, fake_owm)
    assert fake_owm.calls == 2
    assert [r.query.get("q") for r in fake_owm.requests] == ["Addis Ababa", "Addis Ababa"]
    outcomes = [r["outcome"] for r in service_log() if r.get("logger") == "jobservice.weather"]
    assert outcomes == ["connection_error", "read_timeout"]  # nothing in them says "the request arrived"
