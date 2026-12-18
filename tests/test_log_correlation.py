"""Item 7.2: every HTTP request has its own correlation id; the records of one Job can be linked by job_id.

Checked on the JSON lines the service really writes (`service_log` = server.log_handler), through the whole app
on a migrated SQLite database:
  * the create request: its access line and the Job events carry the SAME correlation id and the job_id;
  * a record written deep inside the Tool (no id passed to it) still gets both — the context crosses boundaries;
  * a later status request has ANOTHER correlation id, and its access line names the same job_id;
  * a replay belongs to its own request and still points back to the request that created the Job.
"""

from __future__ import annotations

import logging

from api_client import ApiClient
from helpers import FakeTool
from jobservice import __version__
from jobservice.api import JobServiceApp
from jobservice.application import Dispatcher, Registry, ToolResult
from jobservice.infrastructure import SqliteJobRepository

deep = logging.getLogger("jobservice.tools.deep_inside")


def tool_that_logs(params):
    deep.info("working on it")  # no correlation_id, no job_id passed: the context adds them
    return ToolResult.success({"ok": True})


def make_api(db_path) -> ApiClient:
    repo = SqliteJobRepository(db_path)
    registry = Registry()
    registry.register(FakeTool(behaviour=tool_that_logs))
    # contract checks off: a test-only operation "fake" is not in openapi.yaml (the logs are under test here)
    return ApiClient(JobServiceApp(Dispatcher(registry, repo), repo, version=__version__), check_contract=False)


def of(lines, correlation_id):
    return [line for line in lines if line.get("correlation_id") == correlation_id]


def test_create_and_status_requests_are_different_but_linked_by_job_id(db_path, service_log):
    # Arrange
    api = make_api(db_path)
    # Act: create, then ask for the state with another request
    created = api.create("fake", {}, headers={"X-Correlation-Id": "create-req-1"})
    job_id = created.json["id"]
    status = api.request("GET", f"/jobs/{job_id}", headers={"X-Correlation-Id": "status-req-2"})
    lines = service_log()
    # Assert: the create request — access line, Job events and the record from inside the Tool
    create_lines = of(lines, "create-req-1")
    events = {line.get("event") for line in create_lines}
    assert events >= {"http.request", "job.created", "job.started", "job.finished"}
    assert all(line["job_id"] == job_id for line in create_lines)
    inside = [line for line in create_lines if line["logger"] == "jobservice.tools.deep_inside"]
    assert inside and inside[0]["message"] == "working on it"
    # ... the status request: its own id, the same job_id, and no Job event (nothing runs on GET)
    assert status.header("X-Correlation-Id") == "status-req-2"
    (status_line,) = of(lines, "status-req-2")
    assert (status_line["event"], status_line["method"], status_line["status"]) == ("http.request", "GET", 200)
    assert status_line["job_id"] == job_id


def test_requests_without_an_id_get_different_generated_ids(db_path, service_log):
    api = make_api(db_path)
    first = api.create("fake", {})
    second = api.request("GET", f"/jobs/{first.json['id']}")
    ids = {first.header("X-Correlation-Id"), second.header("X-Correlation-Id")}
    assert len(ids) == 2
    access = [line for line in service_log() if line.get("event") == "http.request"]
    assert {line["correlation_id"] for line in access} == ids


def test_replay_is_logged_under_its_own_request_and_points_to_the_creator(db_path, service_log):
    api = make_api(db_path)
    first = api.create("fake", {}, key="same-key", headers={"X-Correlation-Id": "first-req"})
    again = api.create("fake", {}, key="same-key", headers={"X-Correlation-Id": "retry-req"})
    assert again.status == 200
    (replayed,) = [line for line in service_log() if line.get("event") == "job.replayed"]
    assert replayed["correlation_id"] == "retry-req"
    assert replayed["created_by_correlation_id"] == "first-req"
    assert replayed["job_id"] == first.json["id"]


def test_records_outside_a_request_stay_without_an_id(service_log):
    logging.getLogger("jobservice.server").info("listening")
    (line,) = service_log()
    assert "correlation_id" not in line and "job_id" not in line


def test_concurrent_requests_do_not_mix_their_ids(db_path, service_log):
    import threading

    api = make_api(db_path)
    ids = [f"thread-{n}" for n in range(8)]
    threads = [threading.Thread(target=api.create, args=("fake", {}),
                                kwargs={"key": f"k-{cid}", "headers": {"X-Correlation-Id": cid}}) for cid in ids]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    lines = service_log()
    for cid in ids:
        jobs = {line["job_id"] for line in of(lines, cid) if "job_id" in line}
        assert len(jobs) == 1  # one request -> exactly one Job, never another thread's
