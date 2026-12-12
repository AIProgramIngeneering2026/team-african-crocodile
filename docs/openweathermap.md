# OpenWeatherMap — the external operation and its contract

The only external call of the service ([ADR-0007](adr/0007-openweathermap-adapter-one-call.md)). It is made by
`OpenWeatherMapAdapter` (`src/jobservice/infrastructure/openweathermap.py`) for the operation `get_weather`
(WeatherTool, [tool-contract.md §4.2](tool-contract.md#42-get_weather---weathertool-version-get_weather1)).
Nothing else in the code knows the provider's URL, key, field names or status codes.

## 1. Request

```text
GET {OWM_BASE_URL}/weather?q={city}[,{country}]&units={metric|imperial}&appid={OWM_API_KEY}
Accept: application/json
```

| Part | Value | Note |
|---|---|---|
| `OWM_BASE_URL` | `https://api.openweathermap.org/data/2.5` (default) | in tests: `http://127.0.0.1:<port>/data/2.5`, the fake |
| `q` | `Addis Ababa` or `Addis Ababa,ET` | the provider resolves the name; `country` narrows it |
| `units` | `metric` (°C, m/s) or `imperial` (°F, mph) | always sent: without it the temperature comes in Kelvin |
| `appid` | `OWM_API_KEY` | only in the request: never in logs, errors, Jobs or the repository |

Example with the key hidden: `https://api.openweathermap.org/data/2.5/weather?q=Addis%20Ababa&units=metric&appid=<OWM_API_KEY>`.

## 2. What a successful answer promises (checked before it is used)

| What | Expected | Otherwise |
|---|---|---|
| Status | `200 OK` | §3 |
| `Content-Type` | `application/json` (parameters such as `charset=utf-8` are ignored) | `MALFORMED_RESPONSE`, `details.field = "Content-Type"` |
| Size of the body | at most 1 MiB (`Content-Length` before reading, the bytes while reading) | `MALFORMED_RESPONSE`, `details.field = "body"` |
| Body | a UTF-8 JSON **object** | `MALFORMED_RESPONSE`, `details.field = "body"` |
| Length | as many bytes as `Content-Length` announced | a cut transfer: `WEATHER_SERVICE_UNAVAILABLE`, `cause: connection_error` |

Fields we read (all other fields are ignored, so the provider may add new ones):

| Field | Type | Required | Our field (`WeatherResult`) |
|---|---|---|---|
| `coord.lat`, `coord.lon` | number | yes | `lat`, `lon` |
| `main.temp` | number, °C or °F by `units` | yes | `temperature` |
| `main.humidity` | number, % | yes | `humidity_pct` |
| `main.pressure` | number, hPa (also for `imperial`) | yes | `pressure` (hPa, or inHg for `imperial`) |
| `dt` | integer, Unix time | yes | `observed_at` (ISO 8601, UTC) |
| `name` | string | yes | `city_name` |
| `sys.country` | string | no — the requested `country` is used | `country` |
| `id` | integer | no | `city_id` |
| `wind.speed` | number, m/s or mph | no — `wind_speed_available = false` | `wind_speed` |

A required field that is missing, `null` or of another type gives `MALFORMED_RESPONSE` with `details.field`
(`"main.temp"`) and `details.reason`. A well-formed answer can still carry wrong data: humidity outside 0–100 %,
pressure ≤ 0, temperature outside −100…+70 °C (for example Kelvin sent as °C), wind < 0. WeatherTool refuses such an
answer with `INVALID_DATA` (`details.field` is our field name, e.g. `"temperature"`).

## 3. Error answers of the provider

The provider sends errors as JSON, e.g. `{"cod": "404", "message": "city not found"}`. We decide by the status alone.

| Status | Meaning at the provider | Our error (Job `error`) | Repeat inside the Job |
|---|---|---|---|
| 401 | wrong or blocked API key | `SERVICE_CONFIGURATION_ERROR`, logged as a configuration error | no |
| 404 | city not found | `CITY_NOT_FOUND` | no |
| 429 | too many calls (free plan: 60 per minute) | `RATE_LIMITED`, `retry_after_s` from `Retry-After` | no |
| 500, 502, 503, 504 | failure at the provider | `WEATHER_SERVICE_UNAVAILABLE`, `cause: http_5xx` | once, after 0.5 s |
| any other: another 2xx (`202`), 3xx (not followed), other 4xx / 5xx | not in the contract | `WEATHER_SERVICE_UNAVAILABLE`, `cause: unexpected_status` (other 5xx: `http_5xx`) | no |

## 4. Waiting and repeats

| Limit | Value | When it is reached |
|---|---|---|
| Connect (TCP + TLS) | 3 s | `cause: connect_timeout`, repeat once |
| The whole answer: status line, headers, body | 10 s after the connection is up | `cause: read_timeout`, no repeat |
| The whole operation, the repeat included | 17 s (`ToolContext.deadline_s`) | `cause: deadline_exceeded` |
| Repeats | at most 1, after 0.5 s; only after no connection, a broken connection or 500/502/503/504; only if at least the connect timeout (3 s) of the budget is left | — |

`GET` changes nothing at the provider, so a repeated request cannot create a duplicate and needs no duplicate
protection. (Our own `Idempotency-Key` protects the Job: a repeated `POST /jobs` does not call the provider again,
ADR-0003.)

## 5. How it is tested

The adapter is never tested against the real provider in CI: the tests talk to a controllable fake
(`tests/fake_openweathermap.py`), a real HTTP server on `127.0.0.1` with a free port. No internet, no key.

```bash
make test-integration          # = python -m pytest tests/integration -ra; the same command runs in CI
```

| What | Where |
|---|---|
| The fake does what the tests rely on (its own self-test) | `tests/integration/test_fake_openweathermap.py` |
| The successful call through the whole service; the request we send; address and key from the environment; the key never logged; no key → `SERVICE_CONFIGURATION_ERROR`; dropped or cut connection | `tests/integration/test_weather_adapter.py` |
| Status and `Content-Type` against the contract — also when the body is readable weather JSON; 401/404/429/5xx → our codes; redirects not followed | `tests/integration/test_weather_contract.py` |
| A body that breaks the contract → `MALFORMED_RESPONSE`; a well-formed body with implausible values (Kelvin as °C, humidity 150 %) → `INVALID_DATA`, never a result (regression К11, docs/testing.md) | `tests/integration/test_weather_content.py` |
| A hung provider, a body that drips in, the budget cutting a longer timeout, the connect timeout: the Job always ends `error` within its limit, with the cause | `tests/integration/test_weather_timeouts.py` |
| Retries: a 503 or a dropped connection, then success (2 calls); 401/404/429/501, a broken contract, implausible data or a read timeout — exactly 1 call; at most one retry; no retry that the budget cannot fit; the retry gets only the rest of the budget | `tests/integration/test_weather_retries.py` |
| The Tool alone, with a stub provider: parameters, result format | `tests/test_weather_tool.py` |

## 6. Trying the real provider by hand (never in CI)

```bash
export OWM_API_KEY='<your key>'      # PowerShell: $env:OWM_API_KEY = '<your key>'
make run                             # in another terminal:
curl -s -X POST http://127.0.0.1:8000/jobs -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: weather-manual-1' \
  -d '{"operation":"get_weather","params":{"city":"Addis Ababa","country":"ET"}}'
```

The key stays in the shell of the person who runs it. It is not in the repository, not in CI and not in any log.
