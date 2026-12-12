# Architecture of Job Execution Service

## 1. Context diagram (C4 level: Context)

```mermaid
flowchart LR
    researcher["Scientific researcher<br/>[person]<br/>converts temperatures, requests weather"]
    engineer["Civil engineer<br/>[person]<br/>converts lengths"]
    author["Author<br/>[person]<br/>transforms text to Title Case"]
    dev["Developer / student / reviewer<br/>[person]<br/>calls the API from scripts and tests"]

    system["<b>Job Execution Service</b><br/>[our system]<br/>runs small computations as Jobs,<br/>keeps execution history,<br/>allows safe retry"]

    owm["<b>OpenWeatherMap API</b><br/>[external system]<br/>current weather by city name"]

    researcher -- "creates jobs, reads results<br/>(HTTPS, JSON)" --> system
    engineer -- "creates jobs, reads results<br/>(HTTPS, JSON)" --> system
    author -- "creates jobs, reads results<br/>(HTTPS, JSON)" --> system
    dev -- "creates jobs, reads results, health<br/>(HTTPS, JSON)" --> system
    system -- "requests current weather for a city<br/>(HTTPS, JSON, API key)" --> owm
```

**What the arrows show:** runtime **calls** (who sends a request to whom). The arrow points from the caller to the
callee; the label says what is requested and over which protocol. The database is not shown: at this level it is
part of our system (it appears on the component diagram).

**Intentionally not shown:** internal structure, the database, deployment.


## 2. Component diagram (C4 level: Component)

```mermaid
flowchart TB
    client(["HTTP client"])

    subgraph svc["Job Execution Service — one process (ADR-0001)"]
        http["<b>HTTP API layer</b><br/>WSGI app, standard library<br/>(ADR-0006)"]
        disp["<b>Dispatcher</b><br/>application service:<br/>submit job, get job"]
        reg["<b>Registry</b><br/>operation name → Tool"]
        job["<b>Job</b><br/>domain entity:<br/>states and transitions"]

        subgraph tools["Tools — all behind the Tool contract"]
            conv["<b>UnitConverterTool</b><br/>convert_unit"]
            wthr["<b>WeatherTool</b><br/>get_weather"]
            txt["<b>TextTransformTool</b><br/>transform_text"]
        end

        units["<b>UnitRegistry</b><br/>units, dimensions,<br/>factors + versions"]
        cache["<b>WeatherCache</b><br/>in-memory, TTL 10 min<br/>(planned, ADR-0007)"]
        owmA["<b>OpenWeatherMapAdapter</b><br/>implements WeatherProvider"]
        repo["<b>SqliteJobRepository</b><br/>implements JobRepository"]
        health["<b>Health check</b>"]
    end

    db[("Database<br/>SQLite now, PostgreSQL by Practice 7<br/>tables jobs, job_history,<br/>schema_migrations")]
    owm["OpenWeatherMap API<br/>[external]"]

    client -->|"POST /jobs, GET /jobs/{id}"| http
    client -->|"GET /health"| http
    http -->|"submit(operation, params, key)<br/>get(job_id)"| disp
    http -->|"check()"| health
    health -->|"ping()"| repo
    disp -->|"find_by_key, get, add, save"| repo
    disp -->|"get(operation)"| reg
    disp -->|"create, start, complete, fail"| job
    disp -->|"validate, execute"| conv
    disp -->|"validate, execute"| wthr
    disp -->|"validate, execute"| txt
    conv -->|"resolve unit, get factor"| units
    wthr -->|"get / put"| cache
    wthr -->|"current(query, budget)"| owmA
    owmA -->|"HTTPS GET"| owm
    repo -->|"SQL"| db
```

**What the arrows show:** runtime **calls** inside one process (except the two edges leaving the process:
SQL to the database and HTTPS to OpenWeatherMap). The arrow points from caller to callee, and the label names the
method or request. The composition root (`src/jobservice/bootstrap.py`) is not drawn: it only **creates** the objects at startup
(reads configuration from environment variables, builds the Registry, injects the repository and the adapter) and
takes no part in handling a request.

### Components: responsibility and what each one hides from its neighbours

| Component | Responsible for | Hides from neighbours |
|---|---|---|
| **HTTP API layer** | HTTP contract from `openapi.yaml`: routing, body size limit (64 KiB), JSON parsing, `Idempotency-Key` and `X-Correlation-Id` headers, mapping application errors to HTTP status codes and the unified error body. | HTTP protocol details: status codes, headers, JSON shapes. Nothing below it knows that HTTP exists (a CLI could call the Dispatcher the same way). |
| **Dispatcher** | The scenario "run a Job": idempotency lookup, Tool lookup in the Registry, calling `Tool.validate`, creating and saving the Job, `Tool.execute`, recording the result or error. Also startup recovery of interrupted Jobs. | The order of steps and the idempotency rule. Callers only see `submit()` and `get()`. |
| **Registry** | Mapping `operation` name → Tool instance; rejects duplicate names at startup; lists available operations for the `UNKNOWN_OPERATION` error. | Which Tools exist and how they were constructed. The Dispatcher never names a concrete Tool. |
| **Job** (domain) | Job states, allowed transitions, invariants (section 3). Raises `InvalidJobTransition` on a forbidden transition. | Transition rules. Nobody sets `status` directly. |
| **UnitConverterTool** | `convert_unit`: unit aliases (`F`, `°F`, `fahrenheit` -> `F`), dimension check, canonical temperature formulas, factor-based length conversion, half-up rounding, uncertainty propagation. | The conversion algorithm and the unit registry. |
| **UnitRegistry** | Units named in `requirements.md` (scenarios 1, 3, 6), their dimensions, exact factors with id and version. | How factors are stored and versioned. |
| **WeatherTool** | `get_weather`: parameters, one call to `WeatherProvider` within the Job budget, range validation of the provider data (`INVALID_DATA`), imperial pressure in inHg, attribution (ADR-0007). | Range rules and the result format. |
| **WeatherCache** (planned, ADR-0007) | Fresh entries (≤ 10 min) per city + country + units; only successful, validated responses are stored. | Storage of cache entries (in-memory; lost on restart — acceptable). |
| **OpenWeatherMapAdapter** | Translating our request into the OpenWeatherMap call and its answer into our `WeatherData` / `WeatherError`; checks the answer against the provider's contract ([openweathermap.md](openweathermap.md)); connect timeout 3 s, 10 s for the answer, 17 s budget, one bounded retry (see `tool-contract.md`). | URLs, API key, OpenWeatherMap JSON field names, HTTP status codes of the provider. A renamed provider field changes only this component. |
| **SqliteJobRepository** | Storing and loading Jobs; unique constraint on the idempotency key; Job row + history record in one transaction (ADR-0006). Schema only from numbered SQL migrations (`infrastructure/migrator.py`, `python -m jobservice migrate`). | SQL, table layout, the DBMS (SQLite -> PostgreSQL). |
| **Health check** | `GET /health`: process is up and the database answers. | How the database is checked. |

### Allowed dependencies between modules

Arrows in the component diagram point in one direction only. The table says what each module may import;
anything under `jobservice.` that is not listed is refused. Enforced by `tests/test_core_boundaries.py` (ADR-0001).

| Module | May import from our code | May use from outside (standard library) | Must not import | Checked by test |
|---|---|---|---|---|
| `domain/` | `domain`, `codes` | plain stdlib (`datetime`, `enum`, …) | everything else of ours; database, HTTP server, HTTP client |  allow-list + core rule |
| `application/` (Dispatcher, Registry, ports, Tool contract) | `application`, `domain`, `codes` | plain stdlib (`hashlib`, `json`, `uuid`, …) | `api`, `tools`, `infrastructure`, `bootstrap`, `server`; database, HTTP server, HTTP client |  allow-list + core rule |
| `tools/` | `tools`, `application` (Tool contract), `codes` | plain stdlib (`decimal`, `unicodedata`, …) | database, HTTP server, HTTP client |  core rule (own-module list not checked yet) |
| `api/` | `api`, `application`, `domain`, `codes` | plain stdlib; it receives HTTP from `server.py` as WSGI | `tools`, `infrastructure`, `bootstrap`; database, HTTP client |  allow-list + edge rule |
| `infrastructure/` (repositories, migrator, `OpenWeatherMapAdapter`) | `infrastructure`, `application` (ports), `domain`, `codes` | `sqlite3`; HTTP client (`urllib.request`) for the adapter only | `api`, `tools`, `bootstrap`; HTTP server |  edge rule (own-module list not checked yet) |
| `server.py` | `bootstrap` | `wsgiref`, `socketserver` | database, HTTP client |  edge rule |
| `bootstrap.py` (composition root) | everything: it is the only module that knows every concrete class | — | database, HTTP server, HTTP client directly (only through the classes it wires) |  edge rule |
| `__main__.py` (CLI) | `server`, `infrastructure` (migrator) | `argparse`, `sys` | database, HTTP server, HTTP client directly |  edge rule |
| `codes.py` | nothing of ours | — | everything; database, HTTP server, HTTP client |  core rule |

*"Core rule": no database, HTTP server or HTTP client. "Edge rule": the database only in `infrastructure/`, the HTTP
server only in `api/` and `server.py`, HTTP clients only in `infrastructure/`. "Allow-list": only the listed modules
of our own.*


## 3. Job state diagram


```mermaid
stateDiagram-v2
    [*] --> created : submit() — operation known,<br/>Tool.validate passed / save Job
    created --> running : Dispatcher starts execution / set started_at
    running --> done : ToolResult ok / save result, finished_at
    running --> error : ToolResult error, Tool exception<br/>or startup recovery (JOB_INTERRUPTED) / save error
    created --> error : startup recovery (JOB_INTERRUPTED) / save error
    done --> [*]
    error --> [*]

    state running {
        direction LR
        [*] --> step
        step : Tool-internal steps, not Job states.<br/>WeatherTool - resolving, fetching, validating.<br/>Not visible in the API status field.
    }
```

States visible in the API (`Job.status`): `created`, `running`, `done`, `error`. `done` and `error` are **final**.
The weather sub-steps from `requirements.md` (resolving → fetching → validating) are internal steps of the
WeatherTool; the Dispatcher and the API do not see them (the Tool hides its algorithm).

### Allowed transitions

| From | To | Event / guard | Action |
|---|---|---|---|
| (start) | `created` | `POST /jobs`: operation is registered, `Tool.validate` passed, idempotency key is new | Save Job with params, key, request hash, `created_at` |
| `created` | `running` | Dispatcher starts execution | `started_at` |
| `running` | `done` | Tool returned `ToolResult.ok` | Save `result`, `finished_at` |
| `running` | `error` | Tool returned `ToolResult.error`, or raised an unexpected exception (`TOOL_INTERNAL_ERROR`) | Save `error`, `finished_at` |
| `created` / `running` | `error` | Service startup finds a Job that is not final (process stopped while it was being executed) | `error.code = JOB_INTERRUPTED`, `finished_at` |

Requests rejected **before** a Job exists (malformed JSON, unknown operation, invalid parameters, payload too
large, missing `Idempotency-Key`) create no Job and no history record — see `openapi.yaml` and
`tool-contract.md` §3 "Who validates parameters".

### Forbidden transitions and what the system answers

| Attempted transition | Example situation | System answer |
|---|---|---|
| `done` -> `running`, `error` -> `running` | Client wants to "run the same job again" (card K5) | The API has no restart operation. Repeating `POST /jobs` with the **same** `Idempotency-Key` returns the existing Job unchanged (`200`, header `Idempotent-Replayed: true`). To run again, the client sends a **new** key -> a **new** Job; the old Job and its result stay unchanged in history. |
| `done` -> `error`, `error` -> `done` | Late result after recovery, a bug | Domain raises `InvalidJobTransition`; the Job is not changed; logged with correlation id. If it reaches the API: `409 INVALID_JOB_TRANSITION`. |
| any -> `created` | — | Not possible: `created` is only the initial state of a new Job. |
| `created` -> `done` / `done` directly | Skipping execution | Domain raises `InvalidJobTransition` (a Job must pass through `running`). |
| `running` -> `created` | — | Domain raises `InvalidJobTransition`. |
| Cancel (`created`/`running` -> cancelled) | Card K6 | Not supported in v1 — no `cancelled` state, no endpoint ([ADR-0002](adr/0002-synchronous-job-execution.md)). |
