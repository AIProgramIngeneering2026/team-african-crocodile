# Contract of the operator advice (Practice 8, item 8.2)

Plan and boundaries: [advice-plan.md](advice-plan.md). The HTTP part is also in `docs/api/openapi.yaml`
(schemas `Analysis`, `Proposal`, `Decision`, `DecisionRequest`); tests check every response against it.

## 1. The agent is a Tool

The agent is called through the Tool contract (`application/tool.py`, tool-contract.md §1), like every operation:
`validate(context)` checks the form of the input, `execute(context, ctx)` returns `ToolResult.success(answer)`.
The answer is **untrusted data**: the service checks it (section 3) before anything is stored.
The implementation used everywhere in v1 is the mock `MockAdvisorTool`, version `mock-advisor/1`
(`tools/mock_advisor.py`) — prepared answers, no LLM, no network, no key.

### Input: the context

A flat JSON object: path of a Job field → its value (string, number, boolean). Only the fields of the allowlist
that the Job actually has; nothing else. Allowlist (`advice.CONTEXT_FIELDS`):

| Field | From the Job |
|---|---|
| `operation`, `status` | the Job |
| `params.city`, `params.country`, `params.units` | the normalised request |
| `error.code` | the error code |
| `error.details.cause`, `error.details.attempts`, `error.details.retry_after_s`, `error.details.field` | error details of get_weather |
| `result.city_name`, `result.country`, `result.units`, `result.temperature` | the result of a done Job |

A string value containing a registered secret (`OWM_API_KEY`, docs/observability.md §3) is dropped.

Example — a Job that timed out twice:

```json
{
  "operation": "get_weather",
  "status": "error",
  "params.city": "Addis Ababa",
  "params.units": "metric",
  "error.code": "WEATHER_SERVICE_UNAVAILABLE",
  "error.details.cause": "read_timeout",
  "error.details.attempts": 2
}
```

### Output: the suggestion

Exactly these four fields, no other:

```json
{
  "action": "check_provider_status",
  "reason": "The provider did not answer in time. Check its status before anyone sends the request again.",
  "evidence": [
    {"field": "error.code", "value": "WEATHER_SERVICE_UNAVAILABLE"},
    {"field": "error.details.cause", "value": "read_timeout"}
  ],
  "confidence": 0.8
}
```

## 2. Closed list of actions

| `action` | Allowed for Job status | Meaning for the operator |
|---|---|---|
| `no_action` | `done` | the result needs nothing |
| `verify_city` | `done` | the provider answered another city name than asked: check it is the right city |
| `retry_later` | `error` | the client should send a new request later (new Idempotency-Key) |
| `check_provider_status` | `error` | look at the provider's status before retrying |
| `fix_city_name` | `error` | the city was not found: ask for a corrected name or a country |
| `check_configuration` | `error` | the service's provider settings are wrong (`OWM_API_KEY`, `OWM_BASE_URL`) |
| `escalate_to_provider` | `error` | the provider returned data that cannot be right |
| `report_internal_error` | `error` | a bug in the service: report it with the correlation id |

None of them is executed by the service. Accepting one records only that the operator agrees.

## 3. What the service checks before saving (`advice.check_suggestion`)

| Rule | Refusal `details.reason` |
|---|---|
| The answer is a JSON object | `not_an_object` |
| No field that decides or changes state: `decision`, `operator_decision`, `choice`, `comment`, `operator`, `accepted`, `approved`, `auto_approve`, `status`, `job_status`, `proposal_status`, `result`, `error` | `forbidden_field` |
| No other unknown field; all four fields present | `unknown_field`, `missing_field` |
| `action` is in the closed list | `action_not_allowed` |
| `action` fits the Job status (table above) | `action_not_for_status` |
| `reason` is a string, not blank, ≤ 500 characters | `reason_empty`, `reason_too_long` |
| `evidence` is a list of 1–10 objects `{field, value}` | `evidence_empty`, `evidence_malformed` |
| every `evidence` item names a context field and has exactly its value (same type) | `evidence_not_in_context` |
| `confidence` is a number (not boolean), 0 ≤ c ≤ 1 | `confidence_type`, `confidence_out_of_range` |

A refused answer is not stored: there is nothing to accept. The Job is untouched and still readable; the analysis
can be requested again. The agent must answer within the timeout (5 s by default, `JOBSERVICE_AGENT_TIMEOUT_S`).

## 4. HTTP operations

Access: ADR-0004 — no authentication in v1; Job and proposal ids are random UUIDs and are never listed.

### `POST /jobs/{job_id}/analysis` — ask for a suggestion

No body. Checks, in this order, **before the agent is called**:

| Situation | Answer |
|---|---|
| no Job with this id | `404 JOB_NOT_FOUND` |
| operation is not `get_weather` | `422 ANALYSIS_NOT_SUPPORTED` |
| Job is `created` or `running` | `409 JOB_NOT_FINISHED` |
| a proposal already exists | `200` + `Idempotent-Replayed: true`, the stored proposal (the agent is not called) |

Then the agent is asked: `201` with the new proposal, or `504 AGENT_TIMEOUT`, `502 AGENT_UNAVAILABLE`
(the agent failed), `502 AGENT_RESPONSE_INVALID` (section 3; `details.reason`, `details.field`).
Two requests at the same time get the same proposal (same id, same content).

```json
{
  "proposal": {
    "id": "6f1c2d3e-4b5a-4c7d-8e9f-0a1b2c3d4e5f",
    "job_id": "9b2e7c1a-5d4f-4e3b-a2c1-7f6e5d4c3b2a",
    "status": "pending",
    "action": "check_provider_status",
    "reason": "The provider did not answer in time. Check its status before anyone sends the request again.",
    "evidence": [{"field": "error.code", "value": "WEATHER_SERVICE_UNAVAILABLE"},
                 {"field": "error.details.cause", "value": "read_timeout"}],
    "confidence": 0.8,
    "agent": "mock-advisor/1",
    "context": {"operation": "get_weather", "status": "error", "...": "..."},
    "created_at": "2026-12-24T12:00:00.000Z",
    "correlation_id": "c0ffee000001"
  },
  "decision": null
}
```

`proposal.status` is `pending` until a decision exists, then `accepted` or `rejected`. Even with confidence 1 the
proposal waits for a person.

### `GET /jobs/{job_id}/analysis` — what was suggested and decided

`200` with the same body (`decision` filled once decided); `404 JOB_NOT_FOUND`; `404 PROPOSAL_NOT_FOUND` when the
Job exists but was never analysed. Reading never starts an analysis. `GET /jobs/{job_id}` is unchanged.

### `POST /proposals/{proposal_id}/decision` — the operator's decision

```json
{"choice": "accept", "comment": "I will check the provider's status page.", "operator": "OP-17"}
```

`choice` is `accept` or `reject`; `comment` is required, not blank, ≤ 1000 characters; `operator` is a label of
the person (1–64 characters `A-Z a-z 0-9 . _ @ -`; not authenticated, ADR-0004).

| Situation | Answer |
|---|---|
| no such proposal | `404 PROPOSAL_NOT_FOUND` |
| wrong body | `422 VALIDATION_ERROR` (all wrong fields), `400 MALFORMED_REQUEST`, `415` |
| first decision | `201`, the body of `GET …/analysis` with `decision` and the **server** time `decided_at` |
| the same choice and comment again (e.g. the answer was lost) | `200` + `Idempotent-Replayed: true`, the stored decision with its original time |
| another choice or comment | `409 DECISION_CONFLICT`; `details` show the stored choice and time |

The first decision is final. It changes nothing else: the Job's status, result and error stay as they were.

```json
"decision": {
  "choice": "accept",
  "comment": "I will check the provider's status page.",
  "operator": "OP-17",
  "decided_at": "2026-12-24T12:00:05.120Z",
  "correlation_id": "c0ffee000002"
}
```

## 5. Storage

Two tables (migration `0003`, SQLite and PostgreSQL), so the agent's answer and the human decision never mix:

* `job_proposals` — `id`, `job_id` (UNIQUE: one proposal per Job), `action`, `reason`, `evidence_json`,
  `confidence` (CHECK 0…1), `context_json`, `agent_version`, `correlation_id`, `created_at`;
* `proposal_decisions` — `proposal_id` (PRIMARY KEY: one decision per proposal), `choice` (CHECK accept/reject),
  `comment` (CHECK not blank), `operator`, `decided_at`, `correlation_id`.

The rows are written once and never updated.

## 6. Upgrading a database of Practice 7

```bash
python -m jobservice status      # version 2 (Practice 7)
python -m jobservice migrate     # applies 0003_create_proposals: two new tables, jobs untouched
python -m jobservice serve       # the new version refuses to start until this is done
```

Existing Jobs keep their exact `GET /jobs/{id}` answer and have no proposal until someone asks for one.
`tests/test_advice_migration.py` runs this upgrade on SQLite and PostgreSQL: a finished Job written on the old
schema, migration, analysis, decision, restart, and the old client's answer compared byte for byte.
Rollback: docs/advice-plan.md, section 7.
