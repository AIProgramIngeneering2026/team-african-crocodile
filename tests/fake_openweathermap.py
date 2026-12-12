"""A controllable fake of OpenWeatherMap's current-weather endpoint (practice 6, item 6.6).

The fake is a real HTTP server on 127.0.0.1 with a free port, running in a background thread. Tests point our
adapter at it (`OWM_BASE_URL`, or `OpenWeatherMapSettings.base_url`), so everything between our code and the
provider is real: the socket, the status line, the headers, the timeouts, a connection that is cut.
No internet and no API key are needed, so the tests run from a clean clone, locally and in CI.

A test scripts the answers it needs, in order. When the script is empty the fake answers `default`:

    fake.script(ok())                                   # 200, application/json, the Addis Ababa sample below
    fake.script(status(503), ok())                      # a temporary failure, then success
    fake.script(ok(weather(main={"temp": 289.64})))     # correct status and headers, wrong data (Kelvin)
    fake.script(ok(headers={"Content-Type": "text/plain"}))   # readable body, broken HTTP contract
    fake.script(hang(30))                               # reads the request, then answers nothing for 30 s
    fake.script(ok(drip_s=0.05))                        # headers at once, then the body byte by byte
    fake.script(drop())                                 # closes the connection without any answer

Every request is recorded in `fake.requests` (path, query, headers): how many calls were made, which units were
asked for, whether the key was sent.
"""

from __future__ import annotations

import copy
import json
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Mapping
from urllib.parse import parse_qs, urlsplit

WEATHER_PATH = "/data/2.5/weather"
JSON_TYPE = "application/json; charset=utf-8"

# The real answer of GET /data/2.5/weather?q=Addis%20Ababa for our home city (2026-12-12). The provider sent
# Kelvin because the request had no `units`; here the temperatures are converted to units=metric (°C).
ADDIS_ABABA: dict[str, Any] = {
    "coord": {"lon": 38.7469, "lat": 9.025},
    "weather": [{"id": 801, "main": "Clouds", "description": "few clouds", "icon": "02n"}],
    "base": "stations",
    "main": {"temp": 16.49, "feels_like": 15.45, "temp_min": 16.49, "temp_max": 16.49, "pressure": 1020,
             "humidity": 48, "sea_level": 1020, "grnd_level": 772},
    "visibility": 10000,
    "wind": {"speed": 5.14, "deg": 30},
    "clouds": {"all": 20},
    "dt": 1797095989,  # 2026-12-12T17:19:49Z
    "sys": {"type": 1, "id": 2453, "country": "ET", "sunrise": 1797046233, "sunset": 1797088011},
    "timezone": 10800,
    "id": 344979,
    "name": "Addis Ababa",
    "cod": 200,
}

# Bodies of the provider's own error answers (same shape as the real ones).
_ERROR_MESSAGES = {
    401: "Invalid API key. Please see https://openweathermap.org/faq#error401 for more info.",
    404: "city not found",
    429: "Your account is temporary blocked due to exceeding of requests limitation of your subscription type.",
}


def weather(**changes: Any) -> dict[str, Any]:
    """The Addis Ababa sample with some parts changed, e.g. `weather(main={"temp": 289.64})` changes only
    `main.temp`. A value of None removes the field: `weather(main={"temp": None})` has no `main.temp`."""
    body = copy.deepcopy(ADDIS_ABABA)
    _merge(body, changes)
    return body


def _merge(target: dict[str, Any], changes: Mapping[str, Any]) -> None:
    for key, value in changes.items():
        if value is None:
            target.pop(key, None)
        elif isinstance(value, Mapping) and isinstance(target.get(key), dict):
            _merge(target[key], value)
        else:
            target[key] = copy.deepcopy(value)


@dataclass
class Reply:
    """What the fake does with one request."""

    status: int = 200
    body: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)
    delay_s: float = 0.0  # wait before the status line: a slow or hung provider
    drip_s: float = 0.0  # wait before every byte of the body: a slow body
    drop: bool = False  # close the connection without sending anything
    content_length: int | None = None  # announce another length than len(body): a transfer that is cut


def json_reply(code: int, payload: Any, *, headers: Mapping[str, str] | None = None, **options: Any) -> Reply:
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
    return Reply(status=code, body=body, headers={"Content-Type": JSON_TYPE, **dict(headers or {})}, **options)


def ok(payload: Any = None, **options: Any) -> Reply:
    """A successful answer: 200, application/json, the sample (or `payload`: a dict, a list or raw bytes)."""
    return json_reply(200, ADDIS_ABABA if payload is None else payload, **options)


def status(code: int, **options: Any) -> Reply:
    """An error answer in the provider's format, e.g. 404 {"cod": "404", "message": "city not found"}."""
    return json_reply(code, {"cod": str(code), "message": _ERROR_MESSAGES.get(code, "Internal error")}, **options)


def hang(seconds: float) -> Reply:
    """Accept the connection and read the request, then send nothing for `seconds` (the answer comes late)."""
    return ok(delay_s=seconds)


def drop() -> Reply:
    """Close the connection without an answer: the client sees 'remote end closed connection'."""
    return Reply(drop=True)


@dataclass(frozen=True)
class Recorded:
    method: str
    path: str
    query: dict[str, str]
    headers: dict[str, str]


class FakeOpenWeatherMap:
    """Use as a context manager (or the `fake_owm` fixture in tests/integration/conftest.py)."""

    def __init__(self, default: Reply | None = None) -> None:
        self.default = default or ok()
        self.requests: list[Recorded] = []
        self._script: list[Reply] = []
        self._lock = threading.Lock()
        self._stopping = threading.Event()
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _handler_for(self))
        # A short poll interval: shutdown() returns in ~0.05 s instead of the default 0.5 s per test.
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.05},
                                        name="fake-openweathermap", daemon=True)

    # ---- lifecycle ------------------------------------------------------------------------------------
    def start(self) -> "FakeOpenWeatherMap":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stopping.set()  # releases handlers that are still "hanging" or dripping a body
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    def __enter__(self) -> "FakeOpenWeatherMap":
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()

    # ---- what tests use -------------------------------------------------------------------------------
    @property
    def base_url(self) -> str:
        """Value for OWM_BASE_URL: the same path prefix as the real https://api.openweathermap.org/data/2.5."""
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}/data/2.5"

    def script(self, *replies: Reply) -> None:
        """Answer the next requests with `replies`, in order; after them, with `default` again."""
        with self._lock:
            self._script.extend(replies)

    @property
    def calls(self) -> int:
        with self._lock:
            return len(self.requests)

    # ---- used by the request handler ------------------------------------------------------------------
    def _next(self, recorded: Recorded) -> Reply:
        with self._lock:
            self.requests.append(recorded)
            return self._script.pop(0) if self._script else self.default

    def _wait(self, seconds: float) -> bool:
        """Sleep, but wake up at once when the fake stops. True = the fake is stopping."""
        return self._stopping.wait(seconds)


def _handler_for(fake: FakeOpenWeatherMap) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:  # noqa: N802 — the name is required by BaseHTTPRequestHandler
            url = urlsplit(self.path)
            query = {name: values[-1] for name, values in parse_qs(url.query, keep_blank_values=True).items()}
            reply = fake._next(Recorded("GET", url.path, query, dict(self.headers.items())))
            self.close_connection = True
            if reply.delay_s and fake._wait(reply.delay_s):
                return  # the fake is stopping: give up the late answer
            if reply.drop:
                return  # nothing is written: the server just closes the connection
            length = len(reply.body) if reply.content_length is None else reply.content_length
            try:
                self.send_response(reply.status)
                for name, value in reply.headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(length))
                self.send_header("Connection", "close")
                self.end_headers()
                if not reply.drip_s:
                    self.wfile.write(reply.body)
                    return
                for i in range(len(reply.body)):
                    if fake._wait(reply.drip_s):
                        return
                    self.wfile.write(reply.body[i : i + 1])
            except OSError:
                pass  # the client gave up (its timeout) and closed the socket — expected in timeout tests

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 — keep the test output clean
            pass

    return Handler
