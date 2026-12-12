"""The content of an answer whose status and headers are acceptable (practice 6, items 6.1 and 6.3).

The adapter turns the provider's JSON into our WeatherData (docs/openweathermap.md §2). A body that is not what
the contract promises — not JSON, not an object, a required field missing, renamed or of another type, too
large — must end the Job with MALFORMED_RESPONSE and NO result: never a crash, never a half-filled result.
"""

from __future__ import annotations

import json

import pytest

from fake_openweathermap import ADDIS_ABABA, ok, weather
from jobservice import codes

ADDIS = {"city": "Addis Ababa"}


def assert_refused(job: dict, code: str, field: str) -> None:
    assert job["status"] == "error", job
    assert job["result"] is None
    assert job["error"]["code"] == code
    assert job["error"]["details"]["field"] == field


# ---- structure of the body -> MALFORMED_RESPONSE ----------------------------------------------------------
@pytest.mark.parametrize(
    "body, field",
    [
        (b"<html>Service temporarily unavailable</html>", "body"),  # e.g. a proxy page with a 200
        (b"[16.49, 48, 1020]", "body"),  # JSON, but not an object
        (b'{"main": {"temp": NaN}}', "body"),  # NaN is not JSON
        (b"\xff\xfe{}", "body"),  # not UTF-8
        (weather(main={"temp": None}), "main.temp"),  # missing
        (weather(main={"temp": None, "temperature": 16.49}), "main.temp"),  # renamed by the provider
        (weather(main={"temp": "N/A"}), "main.temp"),  # another type
        (json.dumps(ADDIS_ABABA).replace('"temp": 16.49', '"temp": 1e400').encode(), "main.temp"),  # inf
        (json.dumps(ADDIS_ABABA).replace('"temp": 16.49', '"temp": ' + "9" * 400).encode(), "main.temp"),  # no float
        (weather(main={"humidity": True}), "main.humidity"),  # a boolean is not a number
        (weather(main={"pressure": None}), "main.pressure"),
        (weather(coord=[9.025, 38.7469]), "coord"),  # not an object
        (weather(dt=None), "dt"),
        (weather(dt=1797095989.5), "dt"),  # not an integer
        (weather(dt=10**20), "dt"),  # not a valid Unix time
        (weather(name=None), "name"),
        (weather(sys={"country": 231}), "sys.country"),  # optional, but if it is there it must be a string
        (weather(wind={"speed": "fast"}), "wind.speed"),
    ],
)
def test_body_that_breaks_the_contract_ends_the_job_with_malformed_response(weather_service, fake_owm, body, field):
    # Arrange
    fake_owm.script(ok(body))
    # Act
    job = weather_service().create("get_weather", ADDIS).json
    # Assert
    assert_refused(job, codes.MALFORMED_RESPONSE, field)


def test_body_larger_than_the_limit_is_refused_without_reading_it(weather_service, fake_owm):
    job = weather_service(max_body_bytes=256).create("get_weather", ADDIS).json
    assert_refused(job, codes.MALFORMED_RESPONSE, "body")
    assert job["error"]["details"]["reason"] == "is larger than 256 bytes"


def test_optional_fields_may_be_missing(weather_service, fake_owm):
    fake_owm.script(ok(weather(id=None, sys=None, wind=None)), ok(weather(sys=None)))
    api = weather_service()
    result = api.create("get_weather", ADDIS).json["result"]
    assert result["city_id"] is None and result["country"] == ""
    assert result["wind_speed"] is None and result["wind_speed_available"] is False
    with_country = api.create("get_weather", {"city": "Addis Ababa", "country": "ET"}).json["result"]
    assert with_country["country"] == "ET"  # the requested country is used when the provider does not send one


def test_new_fields_of_the_provider_are_ignored(weather_service, fake_owm):
    fake_owm.script(ok(weather(air_quality={"aqi": 2}, main={"uv_index": 7})))
    assert weather_service().create("get_weather", ADDIS).json["status"] == "done"
