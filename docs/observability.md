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
