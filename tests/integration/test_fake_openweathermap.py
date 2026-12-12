"""The fake itself (practice 6, item 6.6): it must do exactly what the adapter tests rely on.

Checked with a plain `urllib` client, without any code of the service: if one of these fails, the fake is broken,
not the adapter.
"""

from __future__ import annotations

import http.client
import json
import threading
import time
import urllib.error
import urllib.request

import pytest

from fake_openweathermap import (
    ADDIS_ABABA,
    WEATHER_PATH,
    FakeOpenWeatherMap,
    Reply,
    drop,
    hang,
    ok,
    status,
    weather,
)

QUERY = "/weather?q=Addis%20Ababa&units=metric&appid=test-key"


def get(fake: FakeOpenWeatherMap, timeout: float = 2.0):
    return urllib.request.urlopen(fake.base_url + QUERY, timeout=timeout)


def test_fake_answers_the_sample_weather_by_default_and_records_the_request(fake_owm):
    # Act
    with get(fake_owm) as response:
        body = json.loads(response.read())
    # Assert
    assert response.status == 200
    assert response.headers["Content-Type"] == "application/json; charset=utf-8"
    assert body == ADDIS_ABABA
    (request,) = fake_owm.requests
    assert request.path == WEATHER_PATH
    assert request.query == {"q": "Addis Ababa", "units": "metric", "appid": "test-key"}


def test_fake_plays_the_script_in_order_then_answers_the_default(fake_owm):
    # Arrange
    fake_owm.script(status(503), status(404))
    seen = []
    # Act
    for _ in range(3):
        try:
            with get(fake_owm) as response:
                seen.append(response.status)
        except urllib.error.HTTPError as exc:
            seen.append(exc.code)
            exc.close()
    # Assert
    assert seen == [503, 404, 200]
    assert fake_owm.calls == 3


def test_error_answer_has_the_provider_format(fake_owm):
    fake_owm.script(status(404))
    with pytest.raises(urllib.error.HTTPError) as caught:
        get(fake_owm)
    assert json.loads(caught.value.read()) == {"cod": "404", "message": "city not found"}
    caught.value.close()


def test_weather_changes_only_the_named_fields_and_none_removes_a_field():
    kelvin = weather(main={"temp": 289.64})
    assert kelvin["main"]["temp"] == 289.64
    assert kelvin["main"]["humidity"] == ADDIS_ABABA["main"]["humidity"]
    assert "temp" not in weather(main={"temp": None})["main"]
    assert ADDIS_ABABA["main"]["temp"] == 16.49  # the sample itself is never changed


def test_headers_of_a_reply_can_break_the_contract_while_the_body_stays_readable(fake_owm):
    fake_owm.script(ok(headers={"Content-Type": "text/plain"}))
    with get(fake_owm) as response:
        assert response.headers["Content-Type"] == "text/plain"
        assert json.loads(response.read()) == ADDIS_ABABA


def test_hung_fake_sends_nothing_until_the_client_gives_up(fake_owm):
    fake_owm.script(hang(30))
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        get(fake_owm, timeout=0.3)
    assert time.monotonic() - started < 3


def test_slow_body_arrives_byte_by_byte(fake_owm):
    fake_owm.script(Reply(body=b'{"a": 1}', headers={"Content-Type": "application/json"}, drip_s=0.03))
    started = time.monotonic()
    with get(fake_owm) as response:
        assert response.read() == b'{"a": 1}'
    assert time.monotonic() - started >= 8 * 0.03 * 0.8  # 8 bytes, one per drip (minus timer jitter)


def test_dropped_connection_gives_no_answer_at_all(fake_owm):
    fake_owm.script(drop())
    with pytest.raises(http.client.RemoteDisconnected):
        get(fake_owm)


def test_announced_length_longer_than_the_body_is_a_cut_transfer(fake_owm):
    fake_owm.script(Reply(body=b'{"cod"', headers={"Content-Type": "application/json"}, content_length=100))
    with get(fake_owm) as response:
        with pytest.raises(http.client.IncompleteRead):
            response.read()


def test_stop_releases_a_hung_request_at_once():
    # Arrange: a client waits for a hung answer in another thread
    fake = FakeOpenWeatherMap().start()
    fake.script(hang(30))
    outcome: list[BaseException] = []

    def client() -> None:
        try:
            get(fake, timeout=10)
        except BaseException as exc:  # noqa: BLE001 — the test looks at what the client got
            outcome.append(exc)

    thread = threading.Thread(target=client)
    thread.start()
    while fake.calls == 0:
        time.sleep(0.01)
    # Act
    started = time.monotonic()
    fake.stop()
    thread.join(timeout=5)
    # Assert: the client is not left waiting for 30 s, and stop() itself is quick
    assert time.monotonic() - started < 3
    assert not thread.is_alive()
    assert outcome and isinstance(outcome[0], (ConnectionError, http.client.HTTPException, OSError))
