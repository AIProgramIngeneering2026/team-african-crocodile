"""`get_weather` — WeatherTool, version `get_weather/1` (tool-contract.md §4.2, ADR-0007).

Requirements: scenario 2 (current weather of a city) and scenario 5 (the provider does not answer).

Stage 1 (`validate`, -> 422, no Job): `city` 1–100 characters after trimming; `country` ISO 3166-1 alpha-2 in
    upper case (`INVALID_COUNTRY_CODE`); `units` metric | imperial (`INVALID_UNITS`), default metric; no other field.
Stage 2 (`execute`, -> Job error, kept in history): every failure of the provider call arrives as a WeatherError
    that already has our code; the Tool stores it as the Job error.

The Tool does not know OpenWeatherMap: it talks to the `WeatherProvider` port (ADR-0001).
"""

from __future__ import annotations

import re
from datetime import timezone
from typing import Any, Mapping

from jobservice import codes
from jobservice.application.tool import ToolContext, ToolError, ToolResult
from jobservice.application.weather import IMPERIAL, METRIC, WeatherData, WeatherError, WeatherProvider, WeatherQuery
from jobservice.tools._params import ParamReader

MAX_CITY_LENGTH = 100
UNITS = (METRIC, IMPERIAL)
DEFAULT_UNITS = METRIC
ATTRIBUTION = "Weather data provided by OpenWeather"  # required by the provider (requirements, scenario 2)
HPA_TO_INHG = 0.0295299830714  # 1 hPa in inches of mercury; imperial results show pressure in inHg
_ALLOWED = ("city", "country", "units")
_COUNTRY = re.compile(r"[A-Z]{2}")  # fullmatch: "GB\n" is not a country code (practice 5, task 5.6)
_UNIT_LABELS = {
    METRIC: {"temperature_unit": "C", "pressure_unit": "hPa", "wind_speed_unit": "m/s"},
    IMPERIAL: {"temperature_unit": "F", "pressure_unit": "inHg", "wind_speed_unit": "mph"},
}


class WeatherTool:
    name = "get_weather"
    version = "get_weather/1"

    def __init__(self, provider: WeatherProvider) -> None:
        self._provider = provider

    # ---- Stage 1 --------------------------------------------------------------------------------------
    def validate(self, params: Mapping[str, Any]) -> Mapping[str, Any]:
        r = ParamReader(params, _ALLOWED)

        city = r.string("city", required=True, max_len=MAX_CITY_LENGTH)

        country = r.params.get("country")
        if country is not None and not isinstance(country, str):
            r.fail("country", codes.FIELD_TYPE, "Field must be a string.", country)
            country = None
        elif country is not None and not _COUNTRY.fullmatch(country):
            r.fail("country", codes.INVALID_COUNTRY_CODE,
                   "Country must be an ISO 3166-1 alpha-2 code in upper case, e.g. GB.", country)
            country = None

        units = r.params.get("units")
        if units is None:
            units = DEFAULT_UNITS
        elif not isinstance(units, str):
            r.fail("units", codes.FIELD_TYPE, "Field must be a string.", units)
        elif units not in UNITS:
            r.fail("units", codes.INVALID_UNITS, "Units must be metric or imperial.", units)

        r.raise_if_errors()
        assert city is not None
        normalized: dict[str, Any] = {"city": city.strip(), "units": units}
        if country is not None:
            normalized["country"] = country
        return normalized

    # ---- Stage 2 --------------------------------------------------------------------------------------
    def execute(self, params: Mapping[str, Any], ctx: ToolContext) -> ToolResult:
        query = WeatherQuery(city=params["city"], country=params.get("country"), units=params["units"])
        try:
            data = self._provider.current(query, budget_s=ctx.deadline_s, correlation_id=ctx.correlation_id)
        except WeatherError as err:
            return ToolResult.failure(ToolError(err.code, err.message, err.details, err.retryable))
        return ToolResult.success(weather_result(data, query.units))


def weather_result(data: WeatherData, units: str) -> dict[str, Any]:
    """`WeatherResult` of openapi.yaml, only JSON values (tool-contract.md §2)."""
    pressure = data.pressure_hpa if units == METRIC else round(data.pressure_hpa * HPA_TO_INHG, 2)
    return {
        "city_id": data.city_id,
        "city_name": data.city_name,
        "country": data.country,
        "lat": data.lat,
        "lon": data.lon,
        "units": units,
        "temperature": data.temperature,
        "humidity_pct": data.humidity_pct,
        "pressure": pressure,
        "wind_speed": data.wind_speed,
        "wind_speed_available": data.wind_speed is not None,
        "observed_at": data.observed_at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        "from_cache": False,  # no WeatherCache yet (ADR-0007): every Job asks the provider
        "cached_at": None,
        "attribution": ATTRIBUTION,
        **_UNIT_LABELS[units],
    }
