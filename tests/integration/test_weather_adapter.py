"""Item 6.1: one operation of the project — `get_weather` — calls the external service through the adapter.

The address of the dependency is replaced for the test: the adapter talks to the fake on 127.0.0.1, not to
api.openweathermap.org (through the settings, or through OWM_BASE_URL exactly as in production). The successful
call is checked on the result of the OPERATION IN THE PROJECT — the Job answered by POST /jobs and stored in
SQLite — not on the adapter alone.
"""

from __future__ import annotations

import json
import logging

import pytest

from api_client import ApiClient
from fake_openweathermap import ADDIS_ABABA, JSON_TYPE, WEATHER_PATH, Reply, drop, status
from jobservice import codes
from jobservice.bootstrap import build_app
from jobservice.infrastructure.openweathermap import OpenWeatherMapSettings

ADDIS = {"city": "Addis Ababa"}


# ---- the successful call ------------------------------------------------------------------------------
def test_successful_call_finishes_the_job_with_the_weather_of_the_provider(weather_service, fake_owm):
    # Arrange
    api = weather_service()
    # Act
    created = api.create("get_weather", ADDIS)
    # Assert: the operation in the project succeeded with the provider's data
    assert created.status == 201
    job = created.json
    assert job["status"] == "done" and job["error"] is None
    assert job["tool_version"] == "get_weather/1"
    assert job["params"] == {"city": "Addis Ababa", "units": "metric"}
    result = job["result"]
    assert (result["city_id"], result["city_name"], result["country"]) == (344979, "Addis Ababa", "ET")
    assert (result["lat"], result["lon"]) == (9.025, 38.7469)
    assert (result["temperature"], result["temperature_unit"]) == (16.49, "C")
    assert (result["humidity_pct"], result["pressure"], result["wind_speed"]) == (48.0, 1020.0, 5.14)
    assert result["observed_at"] == "2026-12-12T17:19:49Z"
    assert result["attribution"] == "Weather data provided by OpenWeather"
    # ... and the result is stored: a later GET returns exactly the same Job, without a new provider call
    assert api.get(job["id"]).json == job
    assert fake_owm.calls == 1


def test_adapter_sends_the_documented_request(weather_service, fake_owm, owm_key):
    weather_service().create("get_weather", {"city": "Addis Ababa", "country": "ET", "units": "imperial"})
    (request,) = fake_owm.requests
    assert request.path == WEATHER_PATH
    assert request.query == {"q": "Addis Ababa,ET", "units": "imperial", "appid": owm_key}
    assert request.headers["Accept"] == "application/json"


def test_replayed_request_does_not_call_the_provider_again(weather_service, fake_owm):
    api = weather_service()
    first = api.create("get_weather", ADDIS, key="weather-replay-1")
    again = api.create("get_weather", ADDIS, key="weather-replay-1")
    assert again.status == 200 and again.header("Idempotent-Replayed") == "true"
    assert again.json == first.json
    assert fake_owm.calls == 1  # ADR-0003: the Tool runs once per Idempotency-Key


# ---- configuration: the address and the key of the dependency ----------------------------------------
def test_address_and_key_of_the_dependency_come_from_the_environment(db_path, fake_owm, monkeypatch):
    # Arrange: the production wiring (build_app without `weather=`); only the environment points at the fake
    monkeypatch.setenv("OWM_BASE_URL", fake_owm.base_url)
    monkeypatch.setenv("OWM_API_KEY", "key-from-the-environment")
    api = ApiClient(build_app(db_path))
    # Act
    job = api.create("get_weather", ADDIS).json
    # Assert
    assert job["status"] == "done"
    assert fake_owm.requests[0].query["appid"] == "key-from-the-environment"


def test_settings_default_to_the_real_provider_and_never_print_the_key():
    settings = OpenWeatherMapSettings.from_env({"OWM_API_KEY": "secret-123"})
    assert settings.base_url == "https://api.openweathermap.org/data/2.5"
    assert settings.api_key == "secret-123" and "secret-123" not in repr(settings)
    assert OpenWeatherMapSettings.from_env({}).api_key is None
    assert OpenWeatherMapSettings.from_env({"OWM_API_KEY": "   "}).api_key is None


def test_base_url_must_be_http_or_https():
    with pytest.raises(ValueError):
        OpenWeatherMapSettings(base_url="ftp://api.openweathermap.org/data/2.5")


def test_without_an_api_key_the_job_fails_with_a_configuration_error_and_nothing_is_sent(weather_service, fake_owm):
    job = weather_service(api_key=None).create("get_weather", ADDIS).json
    assert job["status"] == "error" and job["result"] is None
    assert job["error"]["code"] == codes.SERVICE_CONFIGURATION_ERROR
    assert fake_owm.calls == 0


def test_api_key_never_reaches_the_logs_the_job_or_the_response(weather_service, fake_owm, owm_key, caplog):
    # Arrange
    caplog.set_level(logging.DEBUG)
    api = weather_service()
    fake_owm.script(status(404))
    # Act: a failed call and a successful one
    responses = [api.create("get_weather", ADDIS), api.create("get_weather", ADDIS)]
    # Assert
    assert all(owm_key not in r.raw.decode() for r in responses)
    assert caplog.records, "the calls must be logged"
    for record in caplog.records:
        assert owm_key not in record.getMessage() and owm_key not in str(vars(record))
    calls = [r for r in caplog.records if r.name == "jobservice.weather"]
    assert len(calls) == 2 and all("appid" not in r.endpoint and "q=Addis%20Ababa" in r.endpoint for r in calls)


# ---- no usable answer at all ---------------------------------------------------------------------------
def test_dropped_connection_is_a_job_error_not_a_crash(weather_service, fake_owm):
    fake_owm.default = drop()  # every request, a retry too
    job = weather_service().create("get_weather", ADDIS).json
    assert job["status"] == "error" and job["result"] is None
    assert job["error"]["code"] == codes.WEATHER_SERVICE_UNAVAILABLE
    assert job["error"]["details"]["cause"] == "connection_error"


def test_cut_transfer_is_a_connection_error_not_malformed_data(weather_service, fake_owm):
    body = json.dumps(ADDIS_ABABA).encode()
    fake_owm.default = Reply(body=body[:40], headers={"Content-Type": JSON_TYPE}, content_length=len(body))
    job = weather_service().create("get_weather", ADDIS).json
    assert job["error"]["code"] == codes.WEATHER_SERVICE_UNAVAILABLE
    assert job["error"]["details"]["cause"] == "connection_error"
