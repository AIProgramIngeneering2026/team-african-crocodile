"""Fixtures. Helper classes live in tests/helpers.py; the HTTP client in tests/api_client.py.

`repo` is parametrised: every test that uses it (Dispatcher, Tools, villainies) runs against
InMemoryJobRepository, SqliteJobRepository on a freshly migrated database (ADR-0005, decision 5) and — when
JOBSERVICE_TEST_DATABASE_URL is set (CI, `make test-postgres`) — PostgresJobRepository in a fresh schema (ADR-0008).
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from api_client import ApiClient
from helpers import CountingTool, FakeTool, StepClock
from jobservice import __version__
from jobservice.api import JobServiceApp
from jobservice.application import Dispatcher, Registry
from jobservice.infrastructure import InMemoryJobRepository, SqliteJobRepository
from jobservice.infrastructure.migrator import migrate
from jobservice.tools import TextTransformTool, UnitConverterTool


@pytest.fixture
def clock() -> StepClock:
    return StepClock()


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    """A database file after all migrations, as `python -m jobservice migrate` leaves it."""
    path = tmp_path / "jobs.db"
    migrate(path)
    return path


REPO_KINDS = ["memory", "sqlite"] + (["postgres"] if os.environ.get("JOBSERVICE_TEST_DATABASE_URL") else [])


@pytest.fixture(params=REPO_KINDS)
def repo(request: pytest.FixtureRequest, tmp_path: Path):
    if request.param == "memory":
        return InMemoryJobRepository()
    if request.param == "postgres":
        from jobservice.infrastructure import storage

        url = request.getfixturevalue("pg_url")
        storage.migrate(url)
        return storage.open_repository(url)
    path = tmp_path / "repo.db"
    migrate(path)
    return SqliteJobRepository(path)


@pytest.fixture
def fake_tool() -> FakeTool:
    return FakeTool()


@pytest.fixture
def registry(fake_tool: FakeTool) -> Registry:
    reg = Registry()
    reg.register(fake_tool)
    return reg


@pytest.fixture
def dispatcher(registry: Registry, repo, clock: StepClock) -> Dispatcher:
    return Dispatcher(registry, repo, clock=clock)


@pytest.fixture
def real_dispatcher(repo, clock: StepClock) -> Dispatcher:
    """Dispatcher with the two real Tools, as in bootstrap, with a deterministic experiment id."""
    reg = Registry()
    reg.register(UnitConverterTool(new_id=lambda: "generated"))
    reg.register(TextTransformTool(clock=clock))
    return Dispatcher(reg, repo, clock=clock)


# ---- HTTP API over SQLite ---------------------------------------------------------------------------
@pytest.fixture
def counting_tools() -> dict[str, CountingTool]:
    """The real Tools wrapped so that tests can see how many times `execute` ran."""
    return {
        "convert_unit": CountingTool(UnitConverterTool()),
        "transform_text": CountingTool(TextTransformTool()),
    }


@pytest.fixture
def sql_repo(db_path: Path) -> SqliteJobRepository:
    return SqliteJobRepository(db_path)


@pytest.fixture
def app(sql_repo: SqliteJobRepository, counting_tools: dict[str, CountingTool]) -> JobServiceApp:
    reg = Registry()
    for tool in counting_tools.values():
        reg.register(tool)
    dispatcher = Dispatcher(reg, sql_repo)
    dispatcher.recover_interrupted()
    return JobServiceApp(dispatcher, sql_repo, version=__version__)


@pytest.fixture
def api(app: JobServiceApp) -> ApiClient:
    return ApiClient(app)


@pytest.fixture
def service_log():
    """The JSON lines the service writes (server.log_handler: formatter + request/Job context), as dicts."""
    import io
    import json
    import logging

    from jobservice.server import log_handler

    stream = io.StringIO()
    handler = log_handler(stream)
    root = logging.getLogger()
    old_level = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)

    def lines() -> list[dict]:
        return [json.loads(line) for line in stream.getvalue().splitlines() if line.strip()]

    lines.raw = stream.getvalue  # type: ignore[attr-defined]
    yield lines
    root.removeHandler(handler)
    root.setLevel(old_level)


# ---- PostgreSQL (Practice 7, ADR-0008) ------------------------------------------------------------------
# CI and `make test-postgres` set JOBSERVICE_TEST_DATABASE_URL (a database the tests may fill and empty).
# Without it the PostgreSQL cases are skipped, so `make test` still works with nothing installed.
PG_TEST_URL_VAR = "JOBSERVICE_TEST_DATABASE_URL"


@pytest.fixture
def pg_url():
    """A PostgreSQL URL whose search_path is a fresh, empty schema — dropped after the test."""
    import os
    import uuid
    from urllib.parse import quote

    base = os.environ.get(PG_TEST_URL_VAR)
    if not base:
        pytest.skip(f"{PG_TEST_URL_VAR} is not set (PostgreSQL tests run in CI and with `make test-postgres`)")
    import psycopg

    schema = f"t_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(base, autocommit=True) as conn:
        conn.execute(f'CREATE SCHEMA "{schema}"')
    separator = "&" if "?" in base else "?"
    yield f"{base}{separator}options={quote(f'-c search_path={schema}')}"
    with psycopg.connect(base, autocommit=True) as conn:
        conn.execute(f'DROP SCHEMA "{schema}" CASCADE')
