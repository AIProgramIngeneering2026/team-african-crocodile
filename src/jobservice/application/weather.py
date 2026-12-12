"""Weather port (docs/tool-contract.md §4.2, ADR-0007): what WeatherTool needs from a weather provider.

The Tool talks only to `WeatherProvider` and gets our types back: `WeatherData`, or a `WeatherError` that already
carries one of our error codes. Everything about OpenWeatherMap — the URL, the API key, its JSON field names and
its HTTP statuses — stays in the adapter (`infrastructure/openweathermap.py`), so a renamed provider field changes
only the adapter (lecture 103, "Чужой язык внутри системы").
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping, Protocol

METRIC = "metric"
IMPERIAL = "imperial"


@dataclass(frozen=True)
class WeatherQuery:
    """What the user asked for, after `Tool.validate`."""

    city: str
    country: str | None  # ISO 3166-1 alpha-2, e.g. "ET"; None = any country
    units: str  # METRIC or IMPERIAL


@dataclass(frozen=True)
class WeatherData:
    """Current weather in the requested units: temperature °C / °F, wind m/s / mph; pressure always in hPa."""

    city_id: int | None
    city_name: str
    country: str
    lat: float
    lon: float
    temperature: float
    humidity_pct: float
    pressure_hpa: float
    wind_speed: float | None  # None: the provider did not send it
    observed_at: datetime  # timezone-aware, UTC


class WeatherError(Exception):
    """A failed provider call, already in our words: `code` is an ErrorCode from openapi.yaml.

    `retryable` means "a new Job with the same params may succeed later" (as `ToolError.retryable`). Whether to
    repeat the call inside one Job is decided by the adapter alone.
    """

    def __init__(
        self,
        code: str,
        message: str,
        *,
        details: Mapping[str, Any] | None = None,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = dict(details) if details is not None else None
        self.retryable = retryable


class WeatherProvider(Protocol):
    def current(self, query: WeatherQuery, *, budget_s: float, correlation_id: str) -> WeatherData:
        """Current weather for `query`, or raise WeatherError. Gives up after `budget_s` seconds at the latest."""
        ...
