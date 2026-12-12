"""get_weather — WeatherTool behind the WeatherProvider port (practice 6, item 6.1; requirements scenario 2).

Unit level: the provider is a stub that returns our own `WeatherData` or raises `WeatherError`, so these tests need
no network. How the real adapter talks to OpenWeatherMap is tested in tests/integration/ against the fake.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone

import pytest

from jobservice import codes
from jobservice.application import Dispatcher, ParamsInvalid, Registry, ToolContext
from jobservice.application.weather import WeatherData, WeatherError, WeatherQuery
from jobservice.domain import JobStatus
from jobservice.tools import WeatherTool
from jobservice.tools.weather import implausible
from openapi_contract import openapi

CTX = ToolContext(correlation_id="corr-w1", deadline_s=17)

# Our home city, as the adapter translates the provider's answer (tests/fake_openweathermap.py, ADDIS_ABABA).
ADDIS = WeatherData(
    city_id=344979,
    city_name="Addis Ababa",
    country="ET",
    lat=9.025,
    lon=38.7469,
    temperature=16.49,
    humidity_pct=48.0,
    pressure_hpa=1020.0,
    wind_speed=5.14,
    observed_at=datetime(2026, 12, 12, 17, 19, 49, tzinfo=timezone.utc),
)


class StubProvider:
    """Returns `data` or raises `error`; remembers every call (a stub + spy, docs/testing.md §2)."""

    def __init__(self, data: WeatherData = ADDIS, error: WeatherError | None = None) -> None:
        self.data = data
        self.error = error
        self.calls: list[tuple[WeatherQuery, float, str]] = []

    def current(self, query: WeatherQuery, *, budget_s: float, correlation_id: str) -> WeatherData:
        self.calls.append((query, budget_s, correlation_id))
        if self.error is not None:
            raise self.error
        return self.data


def run(params, provider: StubProvider | None = None):
    tool = WeatherTool(provider or StubProvider())
    return tool.execute(tool.validate(params), CTX)


def field_codes(exc: ParamsInvalid) -> dict[str, str]:
    return {e.field: e.code for e in exc.errors}


# ---- Stage 1: form of params -> 422, no Job ---------------------------------------------------------
def test_validate_applies_default_units_and_trims_the_city():
    normalized = WeatherTool(StubProvider()).validate({"city": "  Addis Ababa "})
    assert normalized == {"city": "Addis Ababa", "units": "metric"}


def test_validate_keeps_country_and_imperial_units():
    params = {"city": "London", "country": "GB", "units": "imperial"}
    assert WeatherTool(StubProvider()).validate(params) == params


def test_validate_lists_every_wrong_field_at_once():
    # Arrange
    tool = WeatherTool(StubProvider())
    # Act
    with pytest.raises(ParamsInvalid) as caught:
        tool.validate({"country": "gb", "units": "kelvin", "lang": "am"})
    # Assert
    assert field_codes(caught.value) == {
        "params.city": codes.FIELD_REQUIRED,
        "params.country": codes.INVALID_COUNTRY_CODE,
        "params.units": codes.INVALID_UNITS,
        "params.lang": codes.UNKNOWN_FIELD,
    }


@pytest.mark.parametrize(
    "params, field, code",
    [
        ({"city": ""}, "params.city", codes.FIELD_REQUIRED),
        ({"city": "   "}, "params.city", codes.FIELD_REQUIRED),
        ({"city": 42}, "params.city", codes.FIELD_TYPE),
        ({"city": "x" * 101}, "params.city", codes.VALUE_OUT_OF_RANGE),
        ({"city": "London", "country": "GBR"}, "params.country", codes.INVALID_COUNTRY_CODE),
        ({"city": "London", "country": "GB\n"}, "params.country", codes.INVALID_COUNTRY_CODE),
        ({"city": "London", "country": ""}, "params.country", codes.INVALID_COUNTRY_CODE),
        ({"city": "London", "country": 44}, "params.country", codes.FIELD_TYPE),
        ({"city": "London", "units": "standard"}, "params.units", codes.INVALID_UNITS),
        ({"city": "London", "units": True}, "params.units", codes.FIELD_TYPE),
    ],
)
def test_validate_rejects_a_wrong_field_with_its_code(params, field, code):
    with pytest.raises(ParamsInvalid) as caught:
        WeatherTool(StubProvider()).validate(params)
    assert field_codes(caught.value) == {field: code}


def test_validate_is_pure_and_never_calls_the_provider():
    provider = StubProvider()
    with pytest.raises(ParamsInvalid):
        WeatherTool(provider).validate({"city": ""})
    WeatherTool(provider).validate({"city": "London"})
    assert provider.calls == []


# ---- Stage 2: execute -------------------------------------------------------------------------------
def test_execute_asks_the_provider_with_the_query_the_budget_and_the_correlation_id():
    provider = StubProvider()
    run({"city": "Addis Ababa", "country": "ET"}, provider)
    assert provider.calls == [(WeatherQuery("Addis Ababa", "ET", "metric"), 17, "corr-w1")]


def test_metric_result_has_every_field_of_the_contract():
    # Act
    result = run({"city": "Addis Ababa"})
    # Assert
    assert result.ok
    assert result.data == {
        "city_id": 344979,
        "city_name": "Addis Ababa",
        "country": "ET",
        "lat": 9.025,
        "lon": 38.7469,
        "units": "metric",
        "temperature": 16.49,
        "temperature_unit": "C",
        "humidity_pct": 48.0,
        "pressure": 1020.0,
        "pressure_unit": "hPa",
        "wind_speed": 5.14,
        "wind_speed_unit": "m/s",
        "wind_speed_available": True,
        "observed_at": "2026-12-12T17:19:49Z",
        "from_cache": False,
        "cached_at": None,
        "attribution": "Weather data provided by OpenWeather",
    }
    openapi().schema_validator("WeatherResult").validate(result.data)


def test_imperial_result_shows_fahrenheit_mph_and_pressure_in_inhg():
    data = replace(ADDIS, temperature=61.68, wind_speed=11.5)
    result = run({"city": "Addis Ababa", "units": "imperial"}, StubProvider(data)).data
    assert (result["temperature"], result["temperature_unit"]) == (61.68, "F")
    assert (result["wind_speed"], result["wind_speed_unit"]) == (11.5, "mph")
    assert (result["pressure"], result["pressure_unit"]) == (30.12, "inHg")  # 1020 hPa


def test_missing_wind_is_marked_unavailable_not_omitted():
    data = replace(ADDIS, wind_speed=None)
    result = run({"city": "Addis Ababa"}, StubProvider(data)).data
    assert result["wind_speed"] is None and result["wind_speed_available"] is False


def test_provider_error_becomes_the_tool_error_unchanged():
    error = WeatherError(codes.WEATHER_SERVICE_UNAVAILABLE, "It is down.",
                         details={"cause": "http_5xx", "attempts": 1, "elapsed_ms": 12}, retryable=True)
    result = run({"city": "Addis Ababa"}, StubProvider(error=error))
    assert not result.ok
    assert (result.error.code, result.error.message, result.error.retryable) == (
        codes.WEATHER_SERVICE_UNAVAILABLE, "It is down.", True)
    assert result.error.details == {"cause": "http_5xx", "attempts": 1, "elapsed_ms": 12}


# ---- plausibility of the provider's values -> INVALID_DATA (item 6.3) --------------------------------------
@pytest.mark.parametrize(
    "units, changes, field",
    [
        ("metric", {"temperature": 289.64}, "temperature"),  # Kelvin sent as °C: the regression of item 6.3
        ("metric", {"temperature": -100.1}, "temperature"),
        ("metric", {"temperature": 70.1}, "temperature"),
        ("imperial", {"temperature": 289.64}, "temperature"),  # 143 °C
        ("imperial", {"temperature": -148.5}, "temperature"),
        ("metric", {"humidity_pct": 100.5}, "humidity_pct"),
        ("metric", {"humidity_pct": -1.0}, "humidity_pct"),
        ("metric", {"pressure_hpa": 0.0}, "pressure"),
        ("metric", {"wind_speed": -0.1}, "wind_speed"),
    ],
)
def test_implausible_value_is_refused_with_invalid_data_and_our_field_name(units, changes, field):
    # Arrange
    provider = StubProvider(replace(ADDIS, **changes))
    # Act
    result = run({"city": "Addis Ababa", "units": units}, provider)
    # Assert
    assert not result.ok
    assert result.error.code == codes.INVALID_DATA and result.error.details["field"] == field
    assert implausible(replace(ADDIS, **changes), units)[0] == field


@pytest.mark.parametrize(
    "units, changes",
    [
        ("metric", {"temperature": -100.0, "humidity_pct": 0.0}),
        ("metric", {"temperature": 70.0, "humidity_pct": 100.0}),
        ("imperial", {"temperature": -148.0}),  # = −100 °C
        ("imperial", {"temperature": 158.0}),  # = +70 °C
        ("metric", {"wind_speed": 0.0}),
        ("metric", {"wind_speed": None}),
    ],
)
def test_values_on_the_edges_of_the_plausible_ranges_are_accepted(units, changes):
    assert implausible(replace(ADDIS, **changes), units) is None
    assert run({"city": "Addis Ababa", "units": units}, StubProvider(replace(ADDIS, **changes))).ok


# ---- through the Dispatcher: the Job and its history (memory and SQLite) ------------------------------
def weather_dispatcher(repo, clock, provider: StubProvider) -> Dispatcher:
    registry = Registry()
    registry.register(WeatherTool(provider))
    return Dispatcher(registry, repo, clock=clock)


def test_weather_job_is_done_and_its_result_is_stored(repo, clock):
    d = weather_dispatcher(repo, clock, StubProvider())
    job = d.submit("get_weather", {"city": "Addis Ababa"}, idempotency_key="w-1").job
    assert job.status is JobStatus.DONE
    stored = repo.get(job.id)
    assert stored.result["temperature"] == 16.49 and stored.tool_version == "get_weather/1"


def test_failed_provider_call_is_a_job_error_kept_in_history(repo, clock):
    error = WeatherError(codes.WEATHER_SERVICE_UNAVAILABLE, "It is down.", details={"cause": "read_timeout"})
    d = weather_dispatcher(repo, clock, StubProvider(error=error))
    job = d.submit("get_weather", {"city": "Addis Ababa"}, idempotency_key="w-2").job
    stored = repo.get(job.id)
    assert stored.status is JobStatus.ERROR and stored.result is None
    assert stored.error.code == codes.WEATHER_SERVICE_UNAVAILABLE


def test_invalid_params_create_no_job_and_call_nothing(repo, clock):
    provider = StubProvider()
    d = weather_dispatcher(repo, clock, provider)
    with pytest.raises(ParamsInvalid):
        d.submit("get_weather", {"city": "London", "country": "uk"}, idempotency_key="w-3")
    assert repo.find_by_key("w-3") is None and provider.calls == []
