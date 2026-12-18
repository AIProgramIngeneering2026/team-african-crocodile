# Incident: a weather Job ends with WEATHER_SERVICE_UNAVAILABLE after a dropped connection and a timeout (task 7.6)

Status: reproduced, investigated. The external dependency is OpenWeatherMap; the failure is reproduced with the
controllable fake of Practice 6 (`tests/fake_openweathermap.py`), so no key and no internet are needed.
Timeouts and the single retry of Practice 6 are unchanged (docs/openweathermap.md, ADR-0007).

## 1. What the user saw

`POST /jobs` with `get_weather` for Addis Ababa answered `201` with a Job in status `error`:

```json
{"code": "WEATHER_SERVICE_UNAVAILABLE",
 "message": "Request timed out after 1 s. No data returned. You can retry with a new Idempotency-Key.",
 "details": {"cause": "read_timeout", "attempts": 2, "elapsed_ms": 1031}}
```

A later `GET /jobs/{id}` returned the same Job (`200`, same body). (The reproduction shortens the read timeout to
1 s; in production it is 10 s, so the user waits ~10.5 s.)

## 2. Reproduction

```bash
PYTHONPATH=src python -m pytest tests/integration/test_incident_weather_timeout.py -s -o addopts=""
```

What the test does: the fake is scripted `drop()` (reads the request, closes the connection without an answer),
then `hang(30)` (reads the request, answers nothing). One `POST /jobs` with `X-Correlation-Id: incident-7-6`,
then `GET /jobs/{id}` with `X-Correlation-Id: incident-7-6-status`. The test prints the log below and checks
every statement of section 4. It also runs in CI (`make test-integration`).

## 3. Log of one request (safe fragment)

JSON log of the service, as printed by the test; only the fake's random port is replaced by `PORT`.
No key (the endpoint is logged without `appid`), no request body, no user data.

```json
{"ts": "2026-12-18T07:16:03.256+00:00", "level": "INFO", "logger": "jobservice.application.dispatcher", "message": "job.created 60071863-1766-461c-992f-b0932669b3d8 (get_weather)", "event": "job.created", "job_id": "60071863-1766-461c-992f-b0932669b3d8", "operation": "get_weather", "tool_version": "get_weather/1", "correlation_id": "incident-7-6", "status": "created"}
{"ts": "2026-12-18T07:16:03.257+00:00", "level": "INFO", "logger": "jobservice.application.dispatcher", "message": "job.started 60071863-1766-461c-992f-b0932669b3d8 (get_weather)", "event": "job.started", "job_id": "60071863-1766-461c-992f-b0932669b3d8", "operation": "get_weather", "tool_version": "get_weather/1", "correlation_id": "incident-7-6", "status": "running"}
{"ts": "2026-12-18T07:16:03.271+00:00", "level": "WARNING", "logger": "jobservice.weather", "message": "OpenWeatherMap call, attempt 1: connection_error", "correlation_id": "incident-7-6", "endpoint": "http://127.0.0.1:PORT/data/2.5/weather?q=Addis%20Ababa&units=metric", "attempt": 1, "outcome": "connection_error", "elapsed_ms": 13, "job_id": "60071863-1766-461c-992f-b0932669b3d8"}
{"ts": "2026-12-18T07:16:04.289+00:00", "level": "WARNING", "logger": "jobservice.weather", "message": "OpenWeatherMap call, attempt 2: read_timeout", "correlation_id": "incident-7-6", "endpoint": "http://127.0.0.1:PORT/data/2.5/weather?q=Addis%20Ababa&units=metric", "attempt": 2, "outcome": "read_timeout", "elapsed_ms": 1007, "job_id": "60071863-1766-461c-992f-b0932669b3d8"}
{"ts": "2026-12-18T07:16:04.292+00:00", "level": "WARNING", "logger": "jobservice.application.dispatcher", "message": "job.finished 60071863-1766-461c-992f-b0932669b3d8 (get_weather) WEATHER_SERVICE_UNAVAILABLE", "event": "job.finished", "job_id": "60071863-1766-461c-992f-b0932669b3d8", "operation": "get_weather", "tool_version": "get_weather/1", "correlation_id": "incident-7-6", "status": "error", "outcome": "error", "error_code": "WEATHER_SERVICE_UNAVAILABLE", "duration_ms": 1032.6}
{"ts": "2026-12-18T07:16:04.292+00:00", "level": "INFO", "logger": "jobservice.api", "message": "POST /jobs -> 201", "event": "http.request", "correlation_id": "incident-7-6", "method": "POST", "path": "/jobs", "status": 201, "duration_ms": 1037.9, "job_id": "60071863-1766-461c-992f-b0932669b3d8"}
{"ts": "2026-12-18T07:16:04.349+00:00", "level": "INFO", "logger": "jobservice.api", "message": "GET /jobs/60071863-1766-461c-992f-b0932669b3d8 -> 200", "event": "http.request", "correlation_id": "incident-7-6-status", "method": "GET", "path": "/jobs/60071863-1766-461c-992f-b0932669b3d8", "status": 200, "duration_ms": 0.8, "job_id": "60071863-1766-461c-992f-b0932669b3d8"}
```

## 4. Facts confirmed by the log

| # | Fact | Records that show it |
|---|---|---|
| F1 | One creating request; every record of it has `correlation_id = incident-7-6` and the same `job_id` | all records except the last |
| F2 | The Job was created, started and finished inside that request (synchronous execution, ADR-0002) | `job.created` → `job.started` → `job.finished` → `http.request POST /jobs -> 201` |
| F3 | Our adapter made exactly two calls; the first ended with `connection_error` after 13 ms, the second with `read_timeout` after 1007 ms | `jobservice.weather`, `attempt` 1 and 2 |
| F4 | The retry happened once, which is the P6 rule: `connection_error` is retryable, after `read_timeout` there is no third attempt | attempts 1 → 2, then `job.finished` |
| F5 | The Job ended `error` / `WEATHER_SERVICE_UNAVAILABLE` after 1032.6 ms; the HTTP answer was `201` | `job.finished` (`outcome`, `error_code`, `duration_ms`), `http.request` |
| F6 | The later status request is a **different** request (`incident-7-6-status`) about the **same** Job and returned `200` | the last record |
| F7 | No secret reached the log | the test checks that the key and `appid` do not appear |

## 5. Hypotheses (not established by the log)

| # | Hypothesis | Why it is only a hypothesis |
|---|---|---|
| H1 | The provider was overloaded or restarting (first a reset, then no answer) | our log shows only our side: an error class and a time |
| H2 | The problem was in the network between us and the provider (proxy, NAT, firewall), not at the provider | a reset and a silent connection look the same from our side whichever hop caused them |
| H3 | Other users' weather Jobs failed at the same time | the log of one request says nothing about other requests |

## 6. What the log cannot establish

* **Whether the provider received and processed the requests.** `connection_error` covers both "never connected"
  and "the request was sent, then the connection was cut"; `read_timeout` means only that *we* stopped waiting.
  A timeout alone does not prove that there was no effect on the other side. In the reproduction the fake *did*
  receive both requests (`test_what_our_log_cannot_tell_the_provider_did_receive_both_requests`) — our log
  looks exactly the same as if it had received none.
* Whether the provider would have answered after our 1 s (10 s in production).
* Which hop cut the first connection.

For `GET /weather` an unseen effect is harmless — it changes nothing at the provider, so the retry cannot create a
duplicate (ADR-0007). For an operation that changes something outside, the same log would not be enough to say
whether a retry is safe.

## 7. Data that would check the hypotheses

| Hypothesis | Data needed |
|---|---|
| Did the provider receive / process our calls (section 6) | the provider's request log for that time (or, for the fake, `fake.requests`); a request id from the provider in our log, if it sends one |
| H1 provider overloaded | OpenWeatherMap status page / incident history for the time; the share of failed calls of ALL weather Jobs in that minute (from our log: `jobservice.weather` records grouped by `outcome`) |
| H2 network | the same calls from another network or host at the same time; a packet capture (TCP RST vs silence); proxy logs |
| H3 other users affected | all `job.finished` records with `operation = get_weather` in the time window, grouped by `error_code` |

## 8. Follow-up (not done in Practice 7)

* Log whether the request bytes were fully sent before a `connection_error` (`sent: true/false`): it would split
  "never reached the provider" from "reached it, then cut" — the main gap of section 6.
* Count weather call outcomes per minute (metric), so H1/H3 are answered without reading single requests.
