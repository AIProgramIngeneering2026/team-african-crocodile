"""Item 7.4: the service stores its Jobs in PostgreSQL (ADR-0008).

The storage contract itself is tested for every repository through the parametrised `repo` fixture
(test_storage.py, test_dispatcher.py, test_villainies.py …). Here: what only the real server shows — the whole app
on PostgreSQL across a restart, the history written with the Job, and an unreachable server answered with 503.
"""

from __future__ import annotations

import psycopg
import pytest

from api_client import TITLE, ApiClient
from jobservice import codes
from jobservice.application.ports import StorageUnavailable
from jobservice.bootstrap import build_app
from jobservice.infrastructure import storage
from jobservice.infrastructure.postgres_job_repository import PostgresJobRepository

UNREACHABLE = "postgresql://jobservice:jobservice@127.0.0.1:1/jobservice"


def test_a_job_survives_a_restart_of_the_service_on_postgres(pg_url):
    # Arrange
    storage.migrate(pg_url)
    created = ApiClient(build_app(pg_url)).create("transform_text", TITLE, key="pg-restart-1")
    # Act: a NEW app (= the service restarted) reads the Job
    again = ApiClient(build_app(pg_url)).get(created.json["id"])
    # Assert
    assert created.status == 201 and again.status == 200 and again.json == created.json


def test_history_is_written_with_the_job(pg_url):
    storage.migrate(pg_url)
    job_id = ApiClient(build_app(pg_url)).create("transform_text", TITLE).json["id"]
    history = PostgresJobRepository(pg_url).history(job_id)
    assert [(h.from_status, h.to_status) for h in history] == [(None, "created"), ("created", "running"),
                                                               ("running", "done")]
    with psycopg.connect(pg_url) as conn:
        (count,) = conn.execute("SELECT COUNT(*) FROM job_history WHERE job_id = %s", (job_id,)).fetchone()
    assert count == 3


def test_unreachable_postgres_is_storage_unavailable_not_a_crash():
    repo = PostgresJobRepository(UNREACHABLE)
    with pytest.raises(StorageUnavailable):
        repo.get("any")
    with pytest.raises(StorageUnavailable):
        repo.ping()


def test_missing_schema_is_storage_unavailable(pg_url):
    with pytest.raises(StorageUnavailable):  # nobody ran `migrate`: no table `jobs`
        PostgresJobRepository(pg_url).ping()


def test_api_answers_503_when_postgres_goes_away(pg_url):
    from jobservice import __version__
    from jobservice.api import JobServiceApp
    from jobservice.application import Dispatcher, Registry

    repo = PostgresJobRepository(UNREACHABLE)
    api = ApiClient(JobServiceApp(Dispatcher(Registry(), repo), repo, version=__version__))
    response = api.get("some-job")
    assert response.status == 503 and response.json["error"]["code"] == codes.STORAGE_UNAVAILABLE
    assert "jobservice:jobservice" not in response.raw.decode() and "127.0.0.1" not in response.raw.decode()


def test_the_listening_line_shows_the_database_without_its_password(monkeypatch, service_log):
    import logging

    from jobservice.infrastructure.storage import describe

    url = "postgresql://jobservice:Pw-not-for-logs-42@db:5432/jobservice"
    logging.getLogger("jobservice.server").info("listening", extra={"db": describe(url)})
    raw = service_log.raw()
    assert "Pw-not-for-logs-42" not in raw and "postgresql://jobservice:***@db:5432/jobservice" in raw
    assert '"logger": "jobservice.server"' in raw  # nothing else got masked
