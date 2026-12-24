"""Item 8.4: migration 0003 on a database of Practice 7 that already has a finished Job.

The scenario of the task, on SQLite and (with JOBSERVICE_TEST_DATABASE_URL) on PostgreSQL:
  1. a database with the schema of Practice 7 (migrations 0001–0002 only) and a finished get_weather Job;
     the old client reads it (`GET /jobs/{id}`: the body of Practice 7, made by the unchanged `job_to_dto`);
  2. the new service refuses that database until it is migrated; `migrate` applies exactly 0003;
  3. the Job has no proposal yet; the analysis is requested, the decision recorded with a comment;
  4. the service is "restarted" (a new app on the same database): proposal, decision and time are read back;
  5. the old client reads the Job again: byte-for-byte the same answer as in step 1; no new weather call.
The manual run with the real Practice 7 code is in the report (p8.md, «Миграция и совместимость»).
"""

from __future__ import annotations

import json
import shutil

import pytest

from api_client import ApiClient
from helpers import TIMEOUT, ScriptedWeather
from jobservice.api.dto import job_to_dto
from jobservice.application import Dispatcher, Registry
from jobservice.infrastructure import migrator, postgres_migrator, storage
from jobservice.infrastructure.migrator import SchemaNotCurrent
from jobservice.bootstrap import build_app
from jobservice.tools import WeatherTool
from jobservice.tools.mock_advisor import MockAdvisorTool


@pytest.fixture(params=["sqlite", "postgres"])
def target(request, tmp_path):
    """A database at the schema of Practice 7: the migrations up to 0002, with the real files."""
    if request.param == "sqlite":
        directory, source = tmp_path / "p7_migrations", migrator.MIGRATIONS_DIR
    else:
        directory, source = tmp_path / "p7_migrations_pg", postgres_migrator.MIGRATIONS_DIR
    directory.mkdir()
    for name in ("0001_create_jobs.sql", "0002_create_job_history.sql"):
        shutil.copy(source / name, directory / name)
    if request.param == "sqlite":
        db = tmp_path / "p7.db"
        migrator.migrate(db, directory)
    else:
        db = request.getfixturevalue("pg_url")
        postgres_migrator.migrate(db, directory)
    assert storage.current_version(db) == 2
    return db


def old_client_reads(db, job_id) -> bytes:
    """What `GET /jobs/{id}` of Practice 7 returns: job_to_dto did not change in Practice 8."""
    body = job_to_dto(storage.open_repository(db).get(job_id))
    return json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()


def test_a_job_of_practice_7_survives_the_migration_and_gets_advice(target):
    # 1. Practice 7: a get_weather Job that timed out, stored on the old schema
    weather = ScriptedWeather()
    weather.next = TIMEOUT
    registry = Registry()
    registry.register(WeatherTool(weather))
    old_repo = storage.open_repository(target)
    job = Dispatcher(registry, old_repo).submit("get_weather", {"city": "Addis Ababa"},
                                                idempotency_key="p7-job", correlation_id="p7-create").job
    before = old_client_reads(target, job.id)
    assert json.loads(before)["status"] == "error" and weather.calls == 1

    # 2. the new service refuses the old schema; migrate adds exactly 0003
    with pytest.raises(SchemaNotCurrent):
        build_app(target)
    assert storage.migrate(target) == [3]

    # 3. no proposal yet; ask, then decide
    agent = MockAdvisorTool()
    api = ApiClient(build_app(target, weather=weather, agent=agent))
    assert api.get(job.id).raw == before
    none_yet = api.request("GET", f"/jobs/{job.id}/analysis")
    assert none_yet.status == 404 and none_yet.json["error"]["code"] == "PROPOSAL_NOT_FOUND"
    proposed = api.request("POST", f"/jobs/{job.id}/analysis", content_type=None)
    assert proposed.status == 201 and proposed.json["proposal"]["action"] == "check_provider_status"
    decided = api.request("POST", f"/proposals/{proposed.json['proposal']['id']}/decision",
                          json_body={"choice": "accept", "comment": "I will check the provider's log.",
                                     "operator": "OP-17"})
    assert decided.status == 201

    # 4. restart: a new app over the same database reads both records and the original time
    restarted = ApiClient(build_app(target, weather=weather, agent=MockAdvisorTool()))
    after = restarted.request("GET", f"/jobs/{job.id}/analysis")
    assert after.json == decided.json
    assert after.json["decision"]["decided_at"] == decided.json["decision"]["decided_at"]
    assert after.json["decision"]["comment"] == "I will check the provider's log."

    # 5. the old client: the same bytes as before the migration; the weather was not asked again
    assert restarted.get(job.id).raw == before
    assert old_client_reads(target, job.id) == before
    assert weather.calls == 1 and agent.calls == 1
