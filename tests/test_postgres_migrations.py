"""Item 7.4: the PostgreSQL schema is created and changed only by migrations (ADR-0008).

The same rules as for SQLite (tests/test_migrations.py), on a real PostgreSQL server: every test gets a fresh
schema (`pg_url`). Skipped when JOBSERVICE_TEST_DATABASE_URL is not set; CI always sets it.
"""

from __future__ import annotations

import psycopg
import pytest

from jobservice.infrastructure import postgres_migrator, storage
from jobservice.infrastructure.migrator import MIGRATIONS_DIR as SQLITE_DIR
from jobservice.infrastructure.migrator import MigrationError, SchemaNotCurrent, load_migrations


def tables(url: str) -> set[str]:
    with psycopg.connect(url) as conn:
        rows = conn.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema()")
        return {r[0] for r in rows}


def test_migrate_creates_the_schema_once_and_records_it(pg_url):
    assert storage.migrate(pg_url) == [1, 2, 3]
    assert tables(pg_url) == {"jobs", "job_history", "schema_migrations", "job_proposals", "proposal_decisions"}
    assert storage.migrate(pg_url) == []  # second run: nothing to do
    assert storage.current_version(pg_url) == 3 and storage.pending(pg_url) == []


def test_service_refuses_a_database_that_is_not_migrated(pg_url):
    with pytest.raises(SchemaNotCurrent, match="0001_create_jobs, 0002_create_job_history"):
        storage.assert_current(pg_url)
    storage.migrate(pg_url)
    storage.assert_current(pg_url)  # now it starts


def test_postgres_and_sqlite_have_the_same_versions_and_names():
    pg = [(m.version, m.name) for m in load_migrations(postgres_migrator.MIGRATIONS_DIR)]
    assert pg == [(m.version, m.name) for m in load_migrations(SQLITE_DIR)]


def test_an_edited_applied_migration_is_refused(pg_url, tmp_path):
    for m in load_migrations(postgres_migrator.MIGRATIONS_DIR):
        (tmp_path / f"{m.version:04d}_{m.name}.sql").write_text(m.sql, encoding="utf-8")
    postgres_migrator.migrate(pg_url, tmp_path)
    edited = tmp_path / "0001_create_jobs.sql"
    edited.write_text(edited.read_text(encoding="utf-8") + "\n-- edited later\n", encoding="utf-8")
    with pytest.raises(MigrationError, match="was changed after it was applied"):
        postgres_migrator.migrate(pg_url, tmp_path)


def test_a_failing_migration_changes_nothing(pg_url, tmp_path):
    (tmp_path / "0001_broken.sql").write_text("CREATE TABLE a (id INT);\nCREATE TABLE a (id INT);\n")
    with pytest.raises(MigrationError, match="0001_broken failed"):
        postgres_migrator.migrate(pg_url, tmp_path)
    assert tables(pg_url) == {"schema_migrations"}  # table `a` was rolled back with the failed migration
    assert postgres_migrator.current_version(pg_url) == 0


def test_the_database_enforces_the_job_invariants(pg_url):
    storage.migrate(pg_url)
    with psycopg.connect(pg_url) as conn, pytest.raises(psycopg.errors.CheckViolation):
        conn.execute(
            "INSERT INTO jobs (id, operation, params_json, idempotency_key, request_hash, tool_version, "
            "correlation_id, status, created_at) VALUES ('j', 'op', '{}', 'k', 'h', 'v/1', 'c', 'done', now())"
        )  # `done` without a result


def test_unreachable_database_is_a_clear_error_without_the_password():
    url = "postgresql://jobservice:S3cr3t-pw@127.0.0.1:1/jobservice"
    with pytest.raises(MigrationError) as caught:
        storage.migrate(url)
    assert "cannot connect to the database" in str(caught.value) and "S3cr3t-pw" not in str(caught.value)


def test_describe_hides_the_password():
    assert storage.describe("postgresql://u:pw@db:5432/x") == "postgresql://u:***@db:5432/x"
    assert storage.describe("var/jobservice.db") == "var/jobservice.db"
    assert storage.password_of("postgresql://u:pw@db/x") == "pw" and storage.password_of("a.db") is None
