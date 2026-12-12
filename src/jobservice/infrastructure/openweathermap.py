"""OpenWeatherMapAdapter — the only module that knows OpenWeatherMap (tool-contract.md §4.2, ADR-0007).

One external operation, its contract in docs/openweathermap.md:

    GET {OWM_BASE_URL}/weather?q={city}[,{country}]&units={metric|imperial}&appid={OWM_API_KEY}

The adapter translates our `WeatherQuery` into this request and the answer into `WeatherData`, or into a
`WeatherError` with our code. The provider's URL, key, JSON field names and status codes never leave this module.
Before anything is read from an answer it is checked against the contract (item 6.2): a weather answer is
`200 OK` + `Content-Type: application/json`; the provider's error statuses become our codes.
The API key is sent only to the provider: it is never logged and never put into an error.

HTTP client: `urllib.request` from the standard library (ADR-0001 rules 2–3, ADR-0006).
"""

from __future__ import annotations

import json
import logging
import math
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Mapping

from jobservice import codes
from jobservice.application.weather import WeatherData, WeatherError, WeatherQuery

logger = logging.getLogger("jobservice.weather")

DEFAULT_BASE_URL = "https://api.openweathermap.org/data/2.5"
MAX_BODY_BYTES = 1024 * 1024  # card K7: a bigger answer is refused, not read into memory
USER_AGENT = "jobservice-get_weather/1"

_CONFIGURATION_MESSAGE = "The weather service is not configured correctly. Please tell the operator of the service."
_MALFORMED_MESSAGE = "The weather service sent an answer that does not match its contract. No data returned."
_RETRY_HINT = "No data returned. You can retry with a new Idempotency-Key."
_UNAVAILABLE_MESSAGES = {
    "connect_timeout": "Could not connect to the weather service in time. " + _RETRY_HINT,
    "read_timeout": "Request timed out after {read_s:g} s. " + _RETRY_HINT,
    "connection_error": "The connection to the weather service failed. " + _RETRY_HINT,
    "http_5xx": "The weather service is temporarily unavailable. " + _RETRY_HINT,
    "unexpected_status": "The weather service answered with an unexpected status. " + _RETRY_HINT,
}
JSON_MEDIA_TYPE = "application/json"


@dataclass(frozen=True)
class OpenWeatherMapSettings:
    """Configuration of the adapter. From the environment: OWM_API_KEY, OWM_BASE_URL (README, «Сервис»)."""

    api_key: str | None = field(default=None, repr=False)  # repr=False: printing the settings never shows the key
    base_url: str = DEFAULT_BASE_URL
    timeout_s: float = 10.0  # one socket timeout for connect and every read (one attempt, no retry yet)
    max_body_bytes: int = MAX_BODY_BYTES

    def __post_init__(self) -> None:
        if urllib.parse.urlsplit(self.base_url).scheme not in ("http", "https"):
            raise ValueError("OWM_BASE_URL must start with http:// or https://")

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "OpenWeatherMapSettings":
        env = os.environ if environ is None else environ
        api_key = (env.get("OWM_API_KEY") or "").strip() or None
        base_url = (env.get("OWM_BASE_URL") or "").strip() or DEFAULT_BASE_URL
        return cls(api_key=api_key, base_url=base_url)


class _NoAnswer(Exception):
    """No usable answer arrived (connection failed, timed out or broke). `cause` goes to details.cause."""

    def __init__(self, cause: str) -> None:
        super().__init__(cause)
        self.cause = cause


@dataclass(frozen=True)
class _Outcome:
    """What one HTTP attempt gave: `data` (success), `error` (a final answer) or `cause` (no usable answer)."""

    label: str  # for the log: the HTTP status, or the cause
    data: WeatherData | None = None
    error: WeatherError | None = None
    cause: str | None = None
    operator_hint: str | None = None  # logged as an ERROR: something the operator of the service must fix


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """The contract has no redirects: a 3xx is an unexpected status, not a new address to send the key to."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


class OpenWeatherMapAdapter:
    """Implements `WeatherProvider` (application/weather.py) on top of OpenWeatherMap."""

    def __init__(self, settings: OpenWeatherMapSettings, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._s = settings
        self._clock = clock
        self._opener = urllib.request.build_opener(_NoRedirects())

    # ---- WeatherProvider -----------------------------------------------------------------------------
    def current(self, query: WeatherQuery, *, budget_s: float, correlation_id: str) -> WeatherData:
        if not self._s.api_key:
            logger.error("OWM_API_KEY is not set: get_weather cannot call OpenWeatherMap",
                         extra={"correlation_id": correlation_id})
            raise WeatherError(codes.SERVICE_CONFIGURATION_ERROR, _CONFIGURATION_MESSAGE)
        params = {"q": f"{query.city},{query.country}" if query.country else query.city, "units": query.units}
        shown = self._url(params)  # what we log: the same request without the key
        url = self._url({**params, "appid": self._s.api_key})
        started = self._clock()
        outcome = self._attempt(url, query, timeout_s=min(self._s.timeout_s, budget_s))
        self._log(outcome, shown, started, correlation_id)
        if outcome.data is not None:
            return outcome.data
        if outcome.error is not None:
            raise outcome.error
        raise self._unavailable(outcome.cause or "connection_error", attempts=1, started=started)

    # ---- one HTTP attempt ----------------------------------------------------------------------------
    def _attempt(self, url: str, query: WeatherQuery, *, timeout_s: float) -> _Outcome:
        try:
            status, headers, body = self._fetch(url, timeout_s)
        except _NoAnswer as exc:
            return _Outcome(label=exc.cause, cause=exc.cause)
        except WeatherError as exc:  # the body was too large: refused before it was read into memory
            return _Outcome(label="body_too_large", error=exc)
        return self._interpret(status, headers, body, query)

    def _interpret(self, status: int, headers: Any, body: bytes, query: WeatherQuery) -> _Outcome:
        """The provider's HTTP contract (docs/openweathermap.md §2–3). Only `200` + `application/json` is weather;
        a readable body does not save an answer whose status or Content-Type breaks the contract."""
        label = str(status)
        if status == 200:
            media_type = (headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if media_type != JSON_MEDIA_TYPE:
                reason = f"is {media_type or 'missing'}, expected {JSON_MEDIA_TYPE}"
                return _Outcome(label=label, error=_malformed("Content-Type", reason))
            try:
                return _Outcome(label=label, data=parse_weather(body, query))
            except WeatherError as exc:
                return _Outcome(label=label, error=exc)
        if status == 401:
            return _Outcome(label=label, error=WeatherError(codes.SERVICE_CONFIGURATION_ERROR, _CONFIGURATION_MESSAGE),
                            operator_hint="OpenWeatherMap refused the API key (401): check OWM_API_KEY")
        if status == 404:
            where = f" in {query.country}" if query.country else ""
            details = {"city": query.city, "country": query.country}
            return _Outcome(label=label, error=WeatherError(codes.CITY_NOT_FOUND,
                                                            f"City '{query.city}'{where} was not found.",
                                                            details=details))
        if status == 429:
            retry_after = _retry_after_s(headers)
            when = f"in {retry_after} s" if retry_after is not None else "later"
            return _Outcome(label=label, error=WeatherError(codes.RATE_LIMITED,
                                                            f"Too many weather requests right now. Retry {when}.",
                                                            details={"retry_after_s": retry_after}, retryable=True))
        if 500 <= status <= 599:
            return _Outcome(label=label, cause="http_5xx")
        return _Outcome(label=label, cause="unexpected_status")  # another 2xx, a 3xx we did not follow, other 4xx

    def _fetch(self, url: str, timeout_s: float) -> tuple[int, Any, bytes]:
        """GET `url`. Returns (status, headers, body) for ANY status; raises _NoAnswer when nothing usable came."""
        request = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": USER_AGENT})
        try:
            with self._opener.open(request, timeout=timeout_s) as response:
                return response.status, response.headers, self._read_body(response)
        except (_NoAnswer, WeatherError):
            raise
        except urllib.error.HTTPError as exc:  # a status >= 400, or a redirect we did not follow
            exc.close()
            return exc.code, exc.headers, b""
        except urllib.error.URLError as exc:  # nothing was received: DNS, refused, connect timeout, TLS
            raise _NoAnswer("connect_timeout" if isinstance(exc.reason, TimeoutError) else "connection_error") from exc
        except TimeoutError as exc:  # connected, but the answer did not come in time
            raise _NoAnswer("read_timeout") from exc
        except Exception as exc:  # noqa: BLE001 — reset, bad status line, cut chunk: the answer is broken.
            # http.client's exceptions cannot be named here: ADR-0001 rule 3 keeps `http` out of infrastructure/.
            raise _NoAnswer("connection_error") from exc

    def _read_body(self, response: Any) -> bytes:
        limit = self._s.max_body_bytes
        declared = _content_length(response.headers)
        if declared is not None and declared > limit:
            raise _malformed("body", f"is larger than {limit} bytes")
        body = response.read(limit + 1)
        if len(body) > limit:
            raise _malformed("body", f"is larger than {limit} bytes")
        if declared is not None and len(body) < declared:
            raise _NoAnswer("connection_error")  # the connection closed before the announced body came
        return body

    # ---- helpers -------------------------------------------------------------------------------------
    def _url(self, params: Mapping[str, str]) -> str:
        query = urllib.parse.urlencode(params, quote_via=urllib.parse.quote)
        return f"{self._s.base_url.rstrip('/')}/weather?{query}"

    def _unavailable(self, cause: str, *, attempts: int, started: float) -> WeatherError:
        details = {"cause": cause, "attempts": attempts, "elapsed_ms": round((self._clock() - started) * 1000)}
        message = _UNAVAILABLE_MESSAGES[cause].format(read_s=self._s.timeout_s)
        return WeatherError(codes.WEATHER_SERVICE_UNAVAILABLE, message, details=details, retryable=True)

    def _log(self, outcome: _Outcome, shown: str, started: float, correlation_id: str, attempt: int = 1) -> None:
        extra = {
            "correlation_id": correlation_id,
            "endpoint": shown,  # without the key
            "attempt": attempt,
            "outcome": outcome.label,
            "elapsed_ms": round((self._clock() - started) * 1000),
        }
        if outcome.operator_hint:  # requirements, scenario 2: a 401 is logged as a configuration error
            logger.error("OpenWeatherMap call, attempt %d: %s — %s", attempt, outcome.label, outcome.operator_hint,
                         extra=extra)
            return
        level = logging.INFO if outcome.data is not None else logging.WARNING
        logger.log(level, "OpenWeatherMap call, attempt %d: %s", attempt, outcome.label, extra=extra)


# ---- the body of a successful answer (docs/openweathermap.md §2) ------------------------------------------
_MISSING = object()


def parse_weather(body: bytes, query: WeatherQuery) -> WeatherData:
    """Read the fields we need. Missing, null or of another type -> MALFORMED_RESPONSE with details.field."""
    try:
        payload = json.loads(body.decode("utf-8"), parse_constant=_no_constants)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise _malformed("body", "is not JSON") from None
    if not isinstance(payload, dict):
        raise _malformed("body", "is not a JSON object")
    name = _required(payload, "name", str, "a string")
    country = _optional(payload, "sys.country", str, "a string")
    city_id = _optional(payload, "id", int, "an integer")
    wind = _optional(payload, "wind.speed", float, "a number")
    return WeatherData(
        city_id=city_id,
        city_name=name or query.city,
        country=country or query.country or "",
        lat=_required(payload, "coord.lat", float, "a number"),
        lon=_required(payload, "coord.lon", float, "a number"),
        temperature=_required(payload, "main.temp", float, "a number"),
        humidity_pct=_required(payload, "main.humidity", float, "a number"),
        pressure_hpa=_required(payload, "main.pressure", float, "a number"),
        wind_speed=wind,
        observed_at=_unix_time(_required(payload, "dt", int, "an integer")),
    )


def _required(payload: dict[str, Any], path: str, kind: type, described: str) -> Any:
    value = _optional(payload, path, kind, described)
    if value is None:
        raise _malformed(path, "is missing")
    return value


def _optional(payload: dict[str, Any], path: str, kind: type, described: str) -> Any:
    """The value at a dotted path, checked against `kind` (float accepts JSON integers); None if absent or null."""
    node: Any = payload
    parts = path.split(".")
    for depth, part in enumerate(parts):
        if not isinstance(node, dict):  # e.g. "coord": [9.0, 38.7] instead of an object
            raise _malformed(".".join(parts[:depth]), "must be an object")
        node = node.get(part, _MISSING)
        if node is _MISSING or node is None:
            return None
    if isinstance(node, bool) or not isinstance(node, (int, float) if kind is float else kind):
        raise _malformed(path, f"must be {described}")
    if kind is float:
        try:
            number = float(node)  # an integer of 400 digits does not fit: OverflowError
        except OverflowError:
            raise _malformed(path, "must be a finite number") from None
        if not math.isfinite(number):  # 1e400 is read as inf
            raise _malformed(path, "must be a finite number")
        return number
    return node


def _unix_time(value: int) -> datetime:
    try:
        return datetime.fromtimestamp(value, timezone.utc)
    except (OverflowError, OSError, ValueError):
        raise _malformed("dt", "is not a valid Unix time") from None


def _malformed(field_name: str, reason: str) -> WeatherError:
    return WeatherError(codes.MALFORMED_RESPONSE, _MALFORMED_MESSAGE, details={"field": field_name, "reason": reason})


def _content_length(headers: Any) -> int | None:
    value = (headers.get("Content-Length") or "").strip()
    return int(value) if value.isdigit() else None


def _retry_after_s(headers: Any) -> int | None:
    """`Retry-After: 30` -> 30. The HTTP-date form is not used by the provider and gives None (no hint)."""
    value = (headers.get("Retry-After") or "").strip()
    return int(value) if value.isdigit() else None


def _no_constants(name: str) -> Any:
    raise ValueError(f"{name} is not JSON")
