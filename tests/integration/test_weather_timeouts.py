"""Item 6.4: bounded waiting — a timeout per attempt and a limit for the whole operation.

Limits of the adapter (docs/openweathermap.md §4): connect 3 s; 10 s for the WHOLE answer (status line, headers
and body); 17 s for the whole operation. Here they are shrunk to tenths of a second, and the fake plays a hung or
a too slow provider over a real socket. Each test checks how the operation ends IN THE PROJECT: the Job is
finished (`error`, never left `running`), within the limit, with WEATHER_SERVICE_UNAVAILABLE and the cause.
"""

from __future__ import annotations

import socket
import time

import pytest

from fake_openweathermap import hang, ok
from jobservice import codes
from jobservice.application.weather import WeatherError, WeatherQuery
from jobservice.infrastructure.openweathermap import OpenWeatherMapAdapter

ADDIS = {"city": "Addis Ababa"}
SLACK_S = 1.5  # how much later than its limit an operation may end on a slow CI machine


def timed_create(api, params=ADDIS):
    started = time.monotonic()
    response = api.create("get_weather", params)
    return response, time.monotonic() - started


def assert_unavailable(job: dict, cause: str) -> dict:
    assert job["status"] == "error" and job["result"] is None, job
    assert job["finished_at"] is not None
    assert job["error"]["code"] == codes.WEATHER_SERVICE_UNAVAILABLE
    assert job["error"]["details"]["cause"] == cause
    return job["error"]


def test_hung_provider_ends_the_job_with_read_timeout_after_the_read_timeout(weather_service, fake_owm):
    # Arrange: the provider accepts the connection, reads the request and then answers nothing for 30 s
    fake_owm.default = hang(30)
    api = weather_service(read_timeout_s=0.3, total_budget_s=5)
    # Act
    response, elapsed = timed_create(api)
    # Assert: the operation ended by itself, after the read timeout and not after 30 s
    assert response.status == 201
    error = assert_unavailable(response.json, "read_timeout")
    assert error["message"].startswith("Request timed out after 0.3 s.")
    assert error["details"]["attempts"] == 1  # a read timeout is never repeated (keeps the worst case ≈ 17 s)
    assert 0.3 <= elapsed < 0.3 + SLACK_S
    assert fake_owm.calls == 1
    # ... and the finished Job is stored: the client that lost the answer can read it later (card K2)
    assert api.get(response.json["id"]).json == response.json


def test_body_that_drips_in_is_cut_off_by_the_time_for_the_whole_answer(weather_service, fake_owm):
    # Arrange: headers at once, then one byte every 50 ms (the body would take 30 s). Every single socket read is
    # quick, so a plain socket timeout would never fire; the time limit is for the whole answer.
    fake_owm.default = ok(drip_s=0.05)
    api = weather_service(read_timeout_s=0.4, total_budget_s=5)
    # Act
    response, elapsed = timed_create(api)
    # Assert
    assert_unavailable(response.json, "read_timeout")
    assert 0.4 <= elapsed < 0.4 + SLACK_S


def test_budget_of_the_operation_cuts_a_longer_read_timeout(weather_service, fake_owm):
    fake_owm.default = hang(30)
    api = weather_service(read_timeout_s=5, total_budget_s=0.4)
    response, elapsed = timed_create(api)
    error = assert_unavailable(response.json, "deadline_exceeded")
    assert error["message"].startswith("The weather service did not answer within 0.4 s.")
    assert 0.4 <= elapsed < 0.4 + SLACK_S


def test_slow_answer_within_the_limits_is_still_a_success(weather_service, fake_owm):
    fake_owm.script(hang(0.2))  # answers after 0.2 s: slow, but inside the 1 s read timeout
    response, _ = timed_create(weather_service(read_timeout_s=1, total_budget_s=5))
    assert response.json["status"] == "done"


def test_connect_uses_the_connect_timeout_and_reports_connect_timeout(weather_service, fake_owm, monkeypatch):
    # Arrange: a connect that never completes. http.client connects with socket.create_connection, so we replace
    # exactly that call and record the timeout it was given.
    seen: list[float] = []

    def connect_never_completes(address, timeout=None, *args, **kwargs):
        seen.append(timeout)
        raise TimeoutError("timed out")

    monkeypatch.setattr(socket, "create_connection", connect_never_completes)
    api = weather_service(connect_timeout_s=0.25, read_timeout_s=5, total_budget_s=5)
    # Act
    response, _ = timed_create(api)
    # Assert
    error = assert_unavailable(response.json, "connect_timeout")
    assert error["message"].startswith("Could not connect to the weather service in 0.25 s.")
    assert seen and all(timeout == 0.25 for timeout in seen)
    assert fake_owm.calls == 0


def test_no_budget_left_means_no_call_at_all(weather_settings, fake_owm):
    adapter = OpenWeatherMapAdapter(weather_settings())
    with pytest.raises(WeatherError) as caught:
        adapter.current(WeatherQuery("Addis Ababa", None, "metric"), budget_s=0, correlation_id="t-0")
    assert caught.value.details["cause"] == "deadline_exceeded"
    assert fake_owm.calls == 0


def test_timeouts_and_budget_must_be_positive(weather_settings):
    with pytest.raises(ValueError):
        weather_settings(read_timeout_s=0)
