# Observability — the structured log (Practice 7)

The service writes one JSON object per line to stderr (`server.JsonFormatter`). Every line has `ts` (UTC, ms),
`level`, `logger` and `message`; the fields below come on top. Nothing else is needed to follow a Job: no
tracing system, no metrics server.

## 1. Job events (item 7.1)

The Dispatcher writes one record per step of a Job's life (`application/dispatcher.py`, `job_event`).

| `event` | When | Level | Extra fields |
|---|---|---|---|
| `job.created` | the Job is stored (`created`) | INFO | — |
| `job.started` | the Tool is about to run (`running`) | INFO | — |
| `job.finished` | the Tool finished: `done` | INFO | `outcome = done`, `error_code = null`, `duration_ms` |
| `job.finished` | a foreseen refusal of the Tool (provider down, implausible data …) | WARNING | `outcome = error`, `error_code`, `duration_ms` |
| `job.finished` | the Tool crashed or broke its contract | ERROR | `outcome = error`, `error_code = TOOL_INTERNAL_ERROR`, `duration_ms` |
| `job.replayed` | a repeated `POST /jobs` with the same Idempotency-Key: the existing Job is returned, nothing runs | INFO | — |
| `job.interrupted` | at startup: a Job left `created`/`running` by a stopped process | WARNING | `outcome = error`, `error_code = JOB_INTERRUPTED` |

Every Job event also has `job_id`, `operation`, `tool_version`, `status` and `correlation_id` — the id of the
request that created the Job.

Example (`get_weather`, the provider did not answer in time):

```json
{"ts": "2026-12-18T07:12:03.418+00:00", "level": "WARNING", "logger": "jobservice.application.dispatcher",
 "message": "job.finished 3f6c…(get_weather) WEATHER_SERVICE_UNAVAILABLE", "event": "job.finished",
 "job_id": "3f6c…", "operation": "get_weather", "tool_version": "get_weather/1", "correlation_id": "a1b2c3d4e5f6",
 "status": "error", "outcome": "error", "error_code": "WEATHER_SERVICE_UNAVAILABLE", "duration_ms": 612.4}
```

**Never in the log:** params and results of a Job (a `transform_text` param is a user's document), request bodies,
the OpenWeatherMap key. Tests: `tests/test_job_events.py`.

## 2. Linking records: correlation id and job_id (item 7.2)

* **One correlation id per HTTP request.** `X-Correlation-Id` from the client if it matches
  `^[A-Za-z0-9._-]{1,64}$`, otherwise a new 12-character id; it is returned in the `X-Correlation-Id` header and in
  the error body.
* **It crosses the boundaries of processing.** The HTTP layer opens `correlation_scope(id)`, the Dispatcher opens
  `job_scope(job_id)` while a Tool runs (`application/observability.py`). `ContextFilter` on the service's handler
  copies both into every record written inside — by a Tool, the OpenWeatherMap adapter or the storage — so no
  function needs the id as a parameter.
* **Every request has an access line** `event = http.request` with `correlation_id`, `method`, `path`, `status`,
  `duration_ms`, and `job_id` when the request created, replayed or read a Job.
* **Execution of a Job** (synchronous inside `POST /jobs`, ADR-0002) is logged under the id of the request that
  created it; the Job keeps that id (`correlation_id` in the Job itself).
* **A later status request** (`GET /jobs/{id}`) has its own correlation id; its access line names the same `job_id`.
  A replayed `POST` is logged under its own id with `created_by_correlation_id` of the creator.

How to follow one Job: `grep '"job_id": "<id>"'` — or filter the JSON lines by `job_id`; how to follow one request:
filter by `correlation_id`.

```text
POST /jobs           correlation_id=create-req-1  http.request  job_id=J   status=201
                     correlation_id=create-req-1  job.created / job.started / job.finished  job_id=J
                     correlation_id=create-req-1  (records of the Tool and its adapter)     job_id=J
GET /jobs/J          correlation_id=status-req-2  http.request  job_id=J   status=200
```

Tests: `tests/test_log_correlation.py` (also eight concurrent requests: their ids never mix).

## 3. What never goes into the log (item 7.2)

| Never logged | How it is kept out |
|---|---|
| Params and results of a Job (`transform_text` gets a user's document) | Job events and access lines carry only ids, codes and timings; no code logs a body |
| The OpenWeatherMap key | the adapter logs the endpoint **without** `appid` (ADR-0007); and, as a last line of defence, the key is registered at startup (`server.protect_secrets`, `SECRET_ENV_VARS`) and `JsonFormatter` replaces it with `***` anywhere in the final line — message, fields, traceback |
| The database password | the URL is logged only through `storage.describe` (`postgresql://user:***@host/db`); driver messages do not contain it. It is **not** registered for masking: a local password is often a plain word that would then be masked everywhere |
| Request bodies, SQL text, file paths in answers | unchanged since Practice 4: they go to the log only as error details, never to the client |

Test with an artificial secret and an artificial document: `tests/test_log_secrets.py` — real requests (a failing
weather call, a transformed and a refused document) leave no trace of either; code that logs the secret by
mistake writes `***`.

## 4. Liveness and readiness (item 7.3)

| Check | Answers | Depends on | Why |
|---|---|---|---|
| `GET /health/live` | always `200 {"status":"ok"}` while the process answers HTTP | nothing: no database, no OpenWeatherMap | an orchestrator restarts a container whose liveness fails; restarting does not repair a database or an external API, it only adds a second outage |
| `GET /health/ready` | `200` when the database answers `SELECT 1 FROM jobs`; otherwise `503` + `Retry-After: 1` | the database (reachable **and** migrated) | while it fails, traffic is not sent to the instance; every call opens a new connection, so readiness returns by itself when the database is back — no restart |
| `GET /health` | the readiness rule | as readiness | kept for clients of Practices 4–6 |

OpenWeatherMap is in neither check: without it only `weather_report` Jobs fail, with
`WEATHER_SERVICE_UNAVAILABLE` / `WEATHER_TIMEOUT` (docs/openweathermap.md); the rest of the service works.

Docker Compose uses readiness as the healthcheck of the `app` service (compose.yaml). Proof:
`tests/test_health_probes.py` — the real PostgreSQL behind a relay that is cut and restored, the same app object
before and after; the manual check with a stopped server is in the report.

## 5. Investigating a failure with the log (item 7.6)

How these records are used is shown on a reproduced incident: [docs/incidents/2026-12-weather-timeout.md](incidents/2026-12-weather-timeout.md)
— facts confirmed by the log, hypotheses, what the log cannot establish, and the data that would check it.
Reproduction: `PYTHONPATH=src python -m pytest tests/integration/test_incident_weather_timeout.py -s -o addopts=""`.

## 6. Operator advice (item 8.6)

The advice of Practice 8 (docs/advice-contract.md) writes one record per step, logger `jobservice.advice`:

| `event` | Level | Fields besides `correlation_id`, `job_id`, `proposal_id` |
|---|---|---|
| `proposal.created` | INFO | `action`, `confidence`, `agent`, `job_status` |
| `proposal.replayed` | INFO | `created_by_correlation_id` — a repeated or concurrent request got the stored proposal |
| `proposal.refused` | WARNING | `reason` (`evidence_not_in_context`, `forbidden_field`, …, `timeout`, `agent_failed`), `field`, `agent`; `proposal_id` is null: nothing was stored |
| `decision.recorded` | INFO | `choice`, `operator`, `action` |
| `decision.replayed` | INFO | `choice`, `decided_by_correlation_id` |
| `decision.conflict` | WARNING | `choice` (stored), `attempted_choice`, `operator` |

`correlation_id` is always that of the CURRENT request, so the analysis and the decision show two ids with the same
`job_id` and `proposal_id`; the `http.request` record of both also carries `proposal_id`. Never logged: the context
sent to the agent, the agent's reason text, the values it quoted, the operator's comment, Job parameters.
Proof: `tests/test_advice_log.py` (also with an artificial `OWM_API_KEY` that slipped into a city name).
