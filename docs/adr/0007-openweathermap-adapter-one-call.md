# ADR-0007: OpenWeatherMap — one call by city name through an adapter with a checked contract, bounded waiting and bounded retries

- **Date:** 2026-12-12
- **Status:** Accepted (Practice 6). Narrows [tool-contract.md §4.2](../tool-contract.md#42-get_weather---weathertool-version-get_weather1) for v1.
- **Deciders:** БалчаНМ, ТегеньСБ

## Context and constraints

- Practice 6: one external operation of the project goes through an adapter and behaves predictably on a normal
  answer, on a connection failure and on a contract violation. The address of the dependency can be replaced in
  tests; the integration tests run with one command and in CI, against a fake, from a clean clone without the
  provider's credentials.
- tool-contract.md §4.2 (Practice 2) planned two provider calls — Geocoding (`resolve_city`) and current weather by
  coordinates — and an in-memory cache with a 10-minute TTL.
- The resource we use: `GET https://api.openweathermap.org/data/2.5/weather?q={CITY}&appid={APIKEY}`
  (free plan: 60 calls per minute). Without `units` the provider answers in Kelvin.
- No third-party runtime package (ADR-0006). HTTP clients only in `infrastructure/`, and there only
  `urllib.request` (ADR-0001, rules 2 and 3).

## Decision

1. **One provider call per Job:** current weather by city name,
   `GET {OWM_BASE_URL}/weather?q={city}[,{country}]&units={metric|imperial}&appid={OWM_API_KEY}`.
   The provider resolves the name; its answer carries the city id, name, country and coordinates, and the result
   shows them, so the user sees which city was used. `units` is always sent.
2. **Port and adapter.** `application/weather.py`: `WeatherProvider.current(query, budget_s, correlation_id)`
   returns `WeatherData` or raises `WeatherError` with our code. `infrastructure/openweathermap.py`:
   `OpenWeatherMapAdapter`, the only module that knows the provider. `tools/weather.py`: `WeatherTool`
   (`get_weather/1`).
3. **The answer is checked against the provider's contract** ([openweathermap.md](../openweathermap.md)) before it
   is used: `200` + `Content-Type: application/json` + a body of at most 1 MiB that is a JSON object with the
   fields we need. Other statuses become our codes (404 → `CITY_NOT_FOUND`, 401 → `SERVICE_CONFIGURATION_ERROR`,
   429 → `RATE_LIMITED`, 5xx → `WEATHER_SERVICE_UNAVAILABLE`); a broken contract → `MALFORMED_RESPONSE`.
   Implausible values in a well-formed answer → `INVALID_DATA` (the Tool checks the ranges).
4. **Waiting is bounded:** connect 3 s, 10 s for the whole answer (status line, headers, body), 17 s for the whole
   operation (`ToolContext.deadline_s`). Every wait is `min(its own timeout, what is left of the 17 s)`. urllib has
   one socket timeout for everything, so the adapter's handler switches it from the connect timeout to the answer
   timeout as soon as the connection is up.
5. **Retries are bounded:** at most one retry, after 0.5 s, only when a repeat can help — no connection, the
   connection broke, HTTP 500/502/503/504 — and only if what is left of the budget still allows a whole connect.
   No retry after a read timeout (keeps the worst case ≈ 17 s), after 4xx or 429, or after a contract violation.
   `GET` changes nothing at the provider, so a repeat cannot create a duplicate: no duplicate protection is needed.
6. **Configuration:** `OWM_API_KEY` — never logged, never in an error, never in the repository; when it is missing
   the Job ends with `SERVICE_CONFIGURATION_ERROR` and nothing is sent. `OWM_BASE_URL` — default
   `https://api.openweathermap.org/data/2.5`; tests point it at the fake. The service starts without a key: only
   `get_weather` needs it.
7. **Tests:** a controllable fake HTTP server (`tests/fake_openweathermap.py`) on `127.0.0.1`,
   `make test-integration`, a CI step with an empty key.

## Alternatives considered

| Alternative | Why not now |
|---|---|
| Geocoding (`/geo/1.0/direct`) + weather by coordinates (tool-contract.md, Practice 2) | Two external operations instead of one: two contracts, two sets of timeouts and failures, half of the budget each. The only gain is `AMBIGUOUS_CITY`; `country` already narrows the search. Revisit below. |
| `requests` / `httpx` | A third-party runtime dependency (ADR-0006) for one GET. |
| `http.client` directly (separate connect and read timeouts out of the box) | ADR-0001 rule 3 keeps `http` out of `infrastructure/`; urllib's handler (`do_open`) is enough. |
| Patching urllib in tests (`unittest.mock`) | Exercises no socket, status line, timeout or cut connection; docs/testing.md: no mocks. |
| The real API in CI | Needs the key as a CI secret and the internet; 60 calls per minute; cannot produce a 503 or a hang on demand. A manual check with the real key stays possible ([openweathermap.md](../openweathermap.md)). |
| Retry until the budget is used up | Hides an outage for 17 s and adds load to a provider that is already failing; one retry covers a lost connection or a restart. |

## Consequences and cost

- **+** Every answer the provider can give ends the Job in a known way, and tests prove it over a real socket.
- **+** The key never reaches logs, Jobs or the repository, and the tests do not need it.
- **−** `AMBIGUOUS_CITY` is not produced in v1: for an ambiguous name the provider picks one city, and the result
  shows which one (name, country, coordinates).
- **−** No `WeatherCache` yet: every Job calls the provider (`from_cache` is always `false`). The 10-minute cache of
  requirements scenario 2 is a separate task.
- **−** The worst case of a Job is still ≈ 17 s (ADR-0002): our HTTP request is held that long.
- **−** A provider that sends its status line and headers byte by byte can stretch the wait: urllib reads them in
  one call. The body is always read with only the time that is left.

## Revisit when

- the 10-minute cache is built (requirements scenario 2): validated results only, key = city + country + units;
- `AMBIGUOUS_CITY` is needed: add the Geocoding call as a second external operation with its own contract;
- several service instances share one key (60 calls per minute): a shared rate limiter.
