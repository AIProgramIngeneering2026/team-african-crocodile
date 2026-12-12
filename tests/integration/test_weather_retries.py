"""Item 6.5: bounded retries — why a call is repeated, how many times, and only within the total time.

Rule (docs/openweathermap.md §3–4, ADR-0007 decision 5): at most ONE repeat, after 0.5 s, and only when a repeat
can help — no connection, a broken connection, HTTP 500/502/503/504 — and only if the rest of the budget still
allows a whole connect. Never after a read timeout, a 4xx / 429 or an answer that breaks the contract.
`GET /weather` changes nothing at the provider, so a repeat cannot create a duplicate: no duplicate protection
(idempotency key) is needed towards OpenWeatherMap.

In the "no retry" tests the answer AFTER the failure would be a success, so a forbidden retry could not hide:
it would turn the Job into `done` and make a second call.
"""

from __future__ import annotations

import logging
import time

import pytest

from fake_openweathermap import drop, hang, ok, status, weather
from jobservice import codes
from jobservice.application.weather import WeatherQuery
from jobservice.infrastructure.openweathermap import OpenWeatherMapAdapter

ADDIS = {"city": "Addis Ababa"}
SLACK_S = 1.5


# ---- a temporary failure: the allowed retry succeeds ------------------------------------------------------
def test_temporary_failure_then_the_allowed_retry_succeeds(weather_service, fake_owm, caplog):
    # Arrange: the provider is restarting — one 503, then the normal answer
    caplog.set_level(logging.INFO)
    fake_owm.script(status(503))
    # Act
    job = weather_service().create("get_weather", ADDIS).json
    # Assert: the user gets the weather, and it took exactly two calls
    assert job["status"] == "done" and job["result"]["temperature"] == 16.49
    assert fake_owm.calls == 2
    calls = [(r.attempt, r.outcome) for r in caplog.records if r.name == "jobservice.weather"]
    assert calls == [(1, "503"), (2, "200")]


@pytest.mark.parametrize("first", [drop(), status(500), status(502), status(504)], ids=["dropped", "500", "502", "504"])
def test_every_transient_failure_is_repeated_once(weather_service, fake_owm, first):
    fake_owm.script(first)
    job = weather_service().create("get_weather", ADDIS).json
    assert job["status"] == "done"
    assert fake_owm.calls == 2


def test_retry_waits_the_retry_delay_first(weather_settings, fake_owm):
    # Arrange: the production delay, measured with a spy instead of waiting
    slept: list[float] = []
    adapter = OpenWeatherMapAdapter(weather_settings(retry_delay_s=0.5), sleep=slept.append)
    fake_owm.script(status(503))
    # Act
    data = adapter.current(WeatherQuery("Addis Ababa", None, "metric"), budget_s=17, correlation_id="r-1")
    # Assert
    assert data.temperature == 16.49
    assert slept == [0.5]


# ---- a failure that a repeat cannot fix: no retry -----------------------------------------------------------
@pytest.mark.parametrize(
    "answer, code",
    [
        (status(401), codes.SERVICE_CONFIGURATION_ERROR),
        (status(404), codes.CITY_NOT_FOUND),
        (status(429, headers={"Retry-After": "60"}), codes.RATE_LIMITED),  # repeating would only make it worse
        (status(501), codes.WEATHER_SERVICE_UNAVAILABLE),  # "not implemented" does not heal in 0.5 s
        (ok(headers={"Content-Type": "text/html"}), codes.MALFORMED_RESPONSE),
        (ok(weather(main={"temp": 289.64})), codes.INVALID_DATA),
    ],
    ids=["401", "404", "429", "501", "content-type", "implausible"],
)
def test_failure_that_a_repeat_cannot_fix_is_not_repeated(weather_service, fake_owm, answer, code):
    # Arrange: after this answer the fake would answer with success
    fake_owm.script(answer)
    # Act
    job = weather_service().create("get_weather", ADDIS).json
    # Assert
    assert job["status"] == "error" and job["error"]["code"] == code
    assert fake_owm.calls == 1


def test_read_timeout_is_not_repeated(weather_service, fake_owm):
    fake_owm.script(hang(30))  # a second call would get the normal answer at once
    job = weather_service(read_timeout_s=0.3).create("get_weather", ADDIS).json
    assert job["error"]["details"]["cause"] == "read_timeout"
    assert job["error"]["details"]["attempts"] == 1
    assert fake_owm.calls == 1


# ---- the limit: how many, and only within the total time ------------------------------------------------
def test_at_most_one_retry(weather_service, fake_owm):
    fake_owm.default = status(503)  # the provider stays down
    job = weather_service().create("get_weather", ADDIS).json
    assert job["error"]["code"] == codes.WEATHER_SERVICE_UNAVAILABLE
    assert job["error"]["details"]["cause"] == "http_5xx"
    assert job["error"]["details"]["attempts"] == 2
    assert fake_owm.calls == 2


def test_no_retry_when_the_rest_of_the_budget_cannot_fit_another_attempt(weather_service, fake_owm):
    # Arrange: the 503 comes after 0.4 s of a 0.5 s budget; a retry needs 0.05 s delay + 0.2 s to connect
    fake_owm.script(status(503, delay_s=0.4))
    api = weather_service(connect_timeout_s=0.2, read_timeout_s=1, total_budget_s=0.5, retry_delay_s=0.05)
    # Act
    job = api.create("get_weather", ADDIS).json
    # Assert: the success that would come next was never asked for
    assert job["error"]["details"]["cause"] == "http_5xx"
    assert job["error"]["details"]["attempts"] == 1
    assert fake_owm.calls == 1


def test_the_retry_gets_only_what_is_left_of_the_budget(weather_service, fake_owm):
    # Arrange: the first call breaks at once; the retry hangs — it must end at the deadline of the operation
    fake_owm.script(drop(), hang(30))
    api = weather_service(connect_timeout_s=0.2, read_timeout_s=5, total_budget_s=0.6)
    # Act
    started = time.monotonic()
    job = api.create("get_weather", ADDIS).json
    elapsed = time.monotonic() - started
    # Assert
    assert job["error"]["details"]["cause"] == "deadline_exceeded"
    assert job["error"]["details"]["attempts"] == 2
    assert 0.6 <= elapsed < 0.6 + SLACK_S


def test_retry_settings_are_checked(weather_settings):
    with pytest.raises(ValueError):
        weather_settings(max_attempts=0)
    with pytest.raises(ValueError):
        weather_settings(retry_delay_s=-1)
