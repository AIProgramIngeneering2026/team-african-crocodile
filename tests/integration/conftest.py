"""Integration tests of the external service (practice 6): our code against a controllable fake OpenWeatherMap.

Everything in this folder talks over a real socket to `tests/fake_openweathermap.py` on 127.0.0.1 — never to the
internet and never with a real API key, so it runs from a clean clone. Only these tests: `make test-integration`.
"""

from __future__ import annotations

from typing import Any, Callable, Iterator

import pytest

from api_client import ApiClient
from fake_openweathermap import FakeOpenWeatherMap
from jobservice.bootstrap import build_app
from jobservice.infrastructure.openweathermap import OpenWeatherMapAdapter, OpenWeatherMapSettings

OWM_TEST_KEY = "test-key-0000-not-a-real-one"  # the fake accepts any key: a real one is never needed


@pytest.fixture
def fake_owm() -> Iterator[FakeOpenWeatherMap]:
    """A fresh fake per test: its script and its recorded requests never leak into another test."""
    with FakeOpenWeatherMap() as fake:
        yield fake


@pytest.fixture
def owm_key() -> str:
    return OWM_TEST_KEY


@pytest.fixture
def weather_settings(fake_owm: FakeOpenWeatherMap) -> Callable[..., OpenWeatherMapSettings]:
    """`weather_settings(**changes)`: settings of the adapter aimed at the fake (the replaced dependency address)."""

    def make(**changes: Any) -> OpenWeatherMapSettings:
        # The production timeouts, except a short retry delay: tests that hit a retryable failure stay fast.
        defaults = {"api_key": OWM_TEST_KEY, "base_url": fake_owm.base_url, "retry_delay_s": 0.01}
        return OpenWeatherMapSettings(**{**defaults, **changes})

    return make


@pytest.fixture
def weather_service(db_path, weather_settings) -> Callable[..., ApiClient]:
    """`weather_service(**changes)`: an HTTP client of the WHOLE service — `build_app` over a migrated SQLite file —
    whose get_weather talks to the fake. Every response is also checked against openapi.yaml (tests/api_client.py)."""

    def make(**changes: Any) -> ApiClient:
        adapter = OpenWeatherMapAdapter(weather_settings(**changes))
        return ApiClient(build_app(db_path, weather=adapter))

    return make
