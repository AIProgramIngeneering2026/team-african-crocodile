# Plan: the agent suggests, the operator decides (Practice 8, item 8.1)

Written before the implementation. The contract details are in [advice-contract.md](advice-contract.md).

## 1. Chosen Job and the advice the operator needs

**Operation: `get_weather`** (Practice 6, ADR-0007). Its finished Jobs end in many different, documented ways —
`done`, `WEATHER_SERVICE_UNAVAILABLE` (timeout or connection error), `CITY_NOT_FOUND`, `RATE_LIMITED`,
`SERVICE_CONFIGURATION_ERROR`, `INVALID_DATA`, `MALFORMED_RESPONSE`, `JOB_INTERRUPTED` — and each needs a different
next step from the person on duty. Today they read the error and decide alone; the next shift sees nothing of it.

The service will suggest **one next step from a closed list** and show the facts of the Job it is based on:

| Job outcome | Suggested action | What the operator then does (outside the service) |
|---|---|---|
| `done`, city found as asked | `no_action` | nothing |
| `done`, the provider returned another city name | `verify_city` | checks that the right city was answered |
| `WEATHER_SERVICE_UNAVAILABLE`, cause `read_timeout` / `connect_timeout` | `check_provider_status` | looks at the provider's status before anyone retries |
| `WEATHER_SERVICE_UNAVAILABLE`, other causes; `RATE_LIMITED`; `JOB_INTERRUPTED` | `retry_later` | the client sends a NEW request later |
| `CITY_NOT_FOUND` | `fix_city_name` | asks the client to correct the city or add the country |
| `SERVICE_CONFIGURATION_ERROR` | `check_configuration` | checks `OWM_API_KEY` / `OWM_BASE_URL` |
| `INVALID_DATA`, `MALFORMED_RESPONSE` | `escalate_to_provider` | reports the provider's data |
| `TOOL_INTERNAL_ERROR` | `report_internal_error` | opens a bug with the correlation id |

Other operations (`convert_unit`, `transform_text`) are out of scope: `transform_text` holds users' documents, which
must not reach an agent. Asking to analyse them gives `422 ANALYSIS_NOT_SUPPORTED`.

## 2. Agent boundaries

**Mock agent** `MockAdvisorTool` (`tools/mock_advisor.py`) — a `Tool` with prepared answers (the table above).
No LLM, no paid API, no key; every check runs locally and in CI.

**Fields the agent receives** — an allowlist, nothing else (`application/advice.py`, `CONTEXT_FIELDS`):
`operation`, `status`, `params.city`, `params.country`, `params.units`, `error.code`, `error.details.cause`,
`error.details.attempts`, `error.details.retry_after_s`, `error.details.field`, `result.city_name`,
`result.country`, `result.units`, `result.temperature`.

**Never passed:** idempotency key, request hash, correlation ids, `error.message` (free text), timestamps, the API
key or any registered secret (a value containing one is dropped), other Jobs, other operations' params.

**The agent is NOT allowed to** — and nothing in the service lets it:

* decide for the operator (accept / reject, comment): such fields in its answer reject the whole answer;
* change the Job: status, result, error — such fields reject the answer; the service never writes the Job here;
* run anything: accepting a suggestion only records consent; the suggested action is not executed, the Job is not
  re-run, OpenWeatherMap is not called.

## 3. Where the code checks what

| Check | Where | Before the agent is called? |
|---|---|---|
| Access rights | ADR-0004 stays: no authentication in v1, ids are random UUIDs, no listing. Reading or deciding needs the Job / proposal id. `operator` is a recorded label, not a login | — |
| Job exists → `404 JOB_NOT_FOUND` | `AnalysisService.request` | yes |
| Operation supported → `422 ANALYSIS_NOT_SUPPORTED` | `AnalysisService.request` | yes |
| Job finished (`done` / `error`) → `409 JOB_NOT_FINISHED` | `AnalysisService.request` | yes |
| A proposal already exists → returned as it is | `AnalysisService.request` | yes (no new call) |
| Context = allowlist, secrets dropped | `advice.build_context` | yes |
| Agent answers in time → `504 AGENT_TIMEOUT`; crashes → `502 AGENT_UNAVAILABLE` | `advice.ask_agent` | — |
| Answer: exact fields, closed action list, action fits the Job status, non-empty reason, 1–10 evidence facts each equal to a context value, confidence 0…1 → `502 AGENT_RESPONSE_INVALID` | `advice.check_suggestion` | after, before saving |
| Decision: choice `accept`/`reject`, non-empty comment, operator label → `422 VALIDATION_ERROR` | `AnalysisService.decide` | — |
| One proposal per Job, one decision per proposal (races) | UNIQUE constraints in the database | — |

## 4. Changes

**API** (openapi.yaml): `POST /jobs/{job_id}/analysis` (request), `GET /jobs/{job_id}/analysis` (read proposal and
decision), `POST /proposals/{proposal_id}/decision` (record the decision). `GET /jobs/{job_id}` does not change —
old clients see exactly what they saw before. Reading a Job never starts an analysis.

**Database:** migration `0003` (SQLite and PostgreSQL) adds two tables; nothing existing changes:
`job_proposals` (the agent's checked answer + the context it saw; `job_id` UNIQUE) and `proposal_decisions` (the
operator's choice, comment, operator label, server time; `proposal_id` UNIQUE). The agent's answer and the human
decision are separate rows. A Job has one attempt in this service (a new attempt is a new Job id, ADR-0003), so
"one proposal per finished attempt" = one per Job.

## 5. Risks and what we do about them

| Risk | Measure |
|---|---|
| The agent invents a fact or a decision | every evidence item is compared with the context; unknown and decision/status fields reject the answer |
| A text in the Job ("approve automatically") steers the agent | the answer is checked by code, not trusted; a decision can only come from `POST …/decision` |
| The agent hangs | timeout (5 s, `JOBSERVICE_AGENT_TIMEOUT_S`), nothing is stored, the request can be repeated |
| Two operators / two requests at once | UNIQUE constraints decide; the loser gets the winner (analysis) or `409` (decision) |
| Personal data or secrets reach the agent or the log | allowlist; `transform_text` excluded; comments, reasons and context are not logged |
| Old clients break | `GET /jobs/{id}` and `POST /jobs` unchanged; migration only adds tables |

## 6. How we check it

Unit tests of the context, the answer checks and the mock; storage tests on memory, SQLite and PostgreSQL;
API scenario tests of 8.5 (both outcomes, running/unknown Job, concurrent analysis and decisions, lost response,
timeout, forbidden action, invented fact, confidence > 1, injected auto-approval, Job unchanged and external call
count unchanged); a migration test from a database of Practice 7; the log test of 8.6; all old tests in CI.

## 7. Rollback

The change is additive. The Practice 7 version refuses to start on a database that has a migration it does not
know (`check_history`: "database is newer"), so a rollback is two steps:

1. drop what migration `0003` added — `DROP TABLE proposal_decisions; DROP TABLE job_proposals;
   DELETE FROM schema_migrations WHERE version = 3;` (proposals and decisions are lost; export them first if needed);
2. deploy the Practice 7 version (`git revert` of the Practice 8 merge commits, or the image of Practice 7).

Jobs are never modified by this feature, so no Job data is lost either way.
