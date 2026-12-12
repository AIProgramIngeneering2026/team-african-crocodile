"""Integration tests of the external service (practice 6): our code against a controllable fake OpenWeatherMap.

Everything in this folder talks over a real socket to `tests/fake_openweathermap.py` on 127.0.0.1 — never to the
internet and never with a real API key, so it runs from a clean clone. Only these tests: `make test-integration`.
"""

from __future__ import annotations

from typing import Iterator

import pytest

from fake_openweathermap import FakeOpenWeatherMap


@pytest.fixture
def fake_owm() -> Iterator[FakeOpenWeatherMap]:
    """A fresh fake per test: its script and its recorded requests never leak into another test."""
    with FakeOpenWeatherMap() as fake:
        yield fake
