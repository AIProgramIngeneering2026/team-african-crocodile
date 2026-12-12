"""Item 6.2: the HTTP status and the mandatory header of an answer are checked against the provider's contract.

Contract of GET /data/2.5/weather (docs/openweathermap.md §2–3): a weather answer is `200 OK` with
`Content-Type: application/json`. A status or a header that breaks the contract ends the Job with the error that
the contract table names — even when the body itself is perfectly readable weather JSON.
"""

from __future__ import annotations

import json
import logging

import pytest

from fake_openweathermap import ADDIS_ABABA, JSON_TYPE, Reply, json_reply, ok, status
from jobservice import codes

ADDIS = {"city": "Addis Ababa"}
READABLE = json.dumps(ADDIS_ABABA).encode()  # the normal sample: the adapter could read it without trouble


def job_error(job: dict) -> dict:
    assert job["status"] == "error", job
    assert job["result"] is None  # no weather from an answer that breaks the contract
    return job["error"]


# ---- the body is readable, but the HTTP answer breaks the contract ---------------------------------------
@pytest.mark.parametrize("content_type", ["text/plain; charset=utf-8", "text/html", "application/jsonp", None])
def test_readable_weather_with_a_wrong_or_missing_content_type_is_refused(weather_service, fake_owm, content_type):
    # Arrange: status 200 and the normal body — only the mandatory header is wrong (or missing)
    headers = {} if content_type is None else {"Content-Type": content_type}
    fake_owm.script(Reply(status=200, body=READABLE, headers=headers))
    # Act
    job = weather_service().create("get_weather", ADDIS).json
    # Assert
    error = job_error(job)
    assert error["code"] == codes.MALFORMED_RESPONSE
    assert error["details"]["field"] == "Content-Type"
    assert error["details"]["reason"] == f"is {(content_type or 'missing').split(';')[0]}, expected application/json"


@pytest.mark.parametrize("code", [201, 202, 203])
def test_readable_weather_with_another_success_status_is_unexpected(weather_service, fake_owm, code):
    fake_owm.default = json_reply(code, ADDIS_ABABA)
    error = job_error(weather_service().create("get_weather", ADDIS).json)
    assert error["code"] == codes.WEATHER_SERVICE_UNAVAILABLE
    assert error["details"]["cause"] == "unexpected_status"


def test_redirect_is_not_followed_so_the_key_never_travels_elsewhere(weather_service, fake_owm):
    fake_owm.script(Reply(status=301, headers={"Location": fake_owm.base_url + "/weather?q=Elsewhere"}))
    error = job_error(weather_service().create("get_weather", ADDIS).json)
    assert error["details"]["cause"] == "unexpected_status"
    assert fake_owm.calls == 1  # the address in Location was never requested


@pytest.mark.parametrize("content_type", ["application/json", "application/json;charset=UTF-8", "Application/JSON"])
def test_parameters_and_case_of_the_content_type_do_not_matter(weather_service, fake_owm, content_type):
    fake_owm.script(ok(headers={"Content-Type": content_type}))
    assert weather_service().create("get_weather", ADDIS).json["status"] == "done"


# ---- the provider's error statuses become our codes -------------------------------------------------------
def test_404_is_city_not_found(weather_service, fake_owm):
    fake_owm.script(status(404))
    error = job_error(weather_service().create("get_weather", {"city": "Atlantis", "country": "GR"}).json)
    assert error["code"] == codes.CITY_NOT_FOUND
    assert error["message"] == "City 'Atlantis' in GR was not found."
    assert error["details"] == {"city": "Atlantis", "country": "GR"}


def test_401_is_a_configuration_error_logged_for_the_operator(weather_service, fake_owm, owm_key, caplog):
    caplog.set_level(logging.WARNING)
    fake_owm.script(status(401))
    error = job_error(weather_service().create("get_weather", ADDIS).json)
    assert error["code"] == codes.SERVICE_CONFIGURATION_ERROR
    assert "API key" not in error["message"] and owm_key not in error["message"]  # the client learns no secret
    (logged,) = [r for r in caplog.records if r.name == "jobservice.weather"]
    assert logged.levelno == logging.ERROR and "check OWM_API_KEY" in logged.getMessage()


@pytest.mark.parametrize("retry_after, expected", [("30", 30), (None, None), ("Sat, 12 Dec 2026 18:00:00 GMT", None)])
def test_429_is_rate_limited_with_the_retry_after_hint(weather_service, fake_owm, retry_after, expected):
    headers = {} if retry_after is None else {"Retry-After": retry_after}
    fake_owm.script(status(429, headers=headers))
    error = job_error(weather_service().create("get_weather", ADDIS).json)
    assert error["code"] == codes.RATE_LIMITED
    assert error["details"] == {"retry_after_s": expected}


@pytest.mark.parametrize("code", [500, 501, 502, 503, 504])
def test_5xx_is_weather_service_unavailable(weather_service, fake_owm, code):
    fake_owm.default = status(code)  # every request fails, a retry included
    error = job_error(weather_service().create("get_weather", ADDIS).json)
    assert error["code"] == codes.WEATHER_SERVICE_UNAVAILABLE
    assert error["details"]["cause"] == "http_5xx"


@pytest.mark.parametrize("code", [400, 403, 405, 418])
def test_other_4xx_statuses_are_unexpected(weather_service, fake_owm, code):
    fake_owm.script(Reply(status=code, body=b"{}", headers={"Content-Type": JSON_TYPE}))
    error = job_error(weather_service().create("get_weather", ADDIS).json)
    assert error["code"] == codes.WEATHER_SERVICE_UNAVAILABLE
    assert error["details"]["cause"] == "unexpected_status"
