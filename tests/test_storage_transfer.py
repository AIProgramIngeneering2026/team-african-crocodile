"""Item 7.4: Jobs move from the old SQLite database to PostgreSQL and are read back through the application."""

from __future__ import annotations

import sqlite3

import pytest

from api_client import TITLE, ApiClient
from jobservice.__main__ import main
from jobservice.bootstrap import build_app
from jobservice.infrastructure import storage
from jobservice.infrastructure.migrator import SchemaNotCurrent
from jobservice.infrastructure.postgres_job_repository import PostgresJobRepository
from jobservice.infrastructure.transfer import TransferError, transfer


@pytest.fixture
def old_db(tmp_path):
    """The old service: a SQLite file with one done Job and one refused Job, made through the API."""
    path = tmp_path / "old.db"
    storage.migrate(path)
    api = ApiClient(build_app(path))
    done = api.create("transform_text", TITLE, key="transfer-done").json
    refused = api.create("convert_unit", {"value": 1, "from_unit": "C", "to_unit": "kg"}, key="transfer-refused").json
    return path, done, refused


def test_jobs_arrive_in_postgres_and_the_app_reads_them_unchanged(old_db, pg_url):
    # Arrange
    path, done, refused = old_db
    storage.migrate(pg_url)
    # Act
    report = transfer(path, pg_url)
    # Assert: through the application on the NEW database, the same answers as on the old one
    api = ApiClient(build_app(pg_url))
    assert (report.jobs_in_source, report.jobs_copied, report.jobs_skipped) == (2, 2, 0)
    assert api.get(done["id"]).json == done
    assert api.get(refused["id"]).json == refused and refused["status"] == "error"
    assert [h.to_status for h in PostgresJobRepository(pg_url).history(done["id"])] == ["created", "running", "done"]
    # the idempotency key keeps its promise after the move: a repeat returns the same Job, no new one
    again = api.create("transform_text", TITLE, key="transfer-done")
    assert again.status == 200 and again.json["id"] == done["id"]


def test_running_it_twice_copies_nothing_the_second_time(old_db, pg_url):
    path, _, _ = old_db
    storage.migrate(pg_url)
    transfer(path, pg_url)
    second = transfer(path, pg_url)
    assert (second.jobs_copied, second.jobs_skipped, second.history_copied) == (0, 2, 0)
    assert len(PostgresJobRepository(pg_url)) == 2


def test_the_source_file_is_not_changed(old_db, pg_url):
    path, _, _ = old_db
    storage.migrate(pg_url)
    before = path.read_bytes()
    transfer(path, pg_url)
    assert path.read_bytes() == before


def test_a_key_taken_by_another_job_rolls_everything_back(old_db, pg_url):
    # Arrange: PostgreSQL already has a different Job under the key "transfer-refused"
    path, _, _ = old_db
    storage.migrate(pg_url)
    ApiClient(build_app(pg_url)).create("transform_text", TITLE, key="transfer-refused")
    # Act / Assert
    with pytest.raises(TransferError, match="idempotency key"):
        transfer(path, pg_url)
    assert len(PostgresJobRepository(pg_url)) == 1  # not even the Job without a conflict arrived


def test_an_unmigrated_target_is_refused(old_db, pg_url):
    path, _, _ = old_db
    with pytest.raises(SchemaNotCurrent):
        transfer(path, pg_url)


def test_cli_prints_counts_and_hides_the_password(old_db, pg_url, capsys):
    path, _, _ = old_db
    storage.migrate(pg_url)
    assert main(["transfer", "--from", str(path), "--to", pg_url]) == 0
    out = capsys.readouterr().out
    assert "copied 2" in out and "history records copied 6" in out
    assert ":jobservice@" not in out and ":***@" in out


def test_cli_needs_a_source_and_a_postgres_target(tmp_path, capsys):
    assert main(["transfer", "--to", "postgresql://u:p@h/db"]) == 2
    assert main(["transfer", "--from", str(tmp_path / "a.db"), "--to", str(tmp_path / "b.db")]) == 2
    assert "needs --from" in capsys.readouterr().err


def test_history_rows_reference_only_copied_jobs(old_db, pg_url):
    path, done, _ = old_db
    with sqlite3.connect(path) as conn:
        (in_source,) = conn.execute("SELECT COUNT(*) FROM job_history").fetchone()
    storage.migrate(pg_url)
    assert transfer(path, pg_url).history_copied == in_source == 6
