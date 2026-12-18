"""Item 7.1: the structured log records the start and the end of every Job, a foreseen refusal included.

Each event is ONE record with time, level, `event`, `job_id`, `operation` and the outcome or the error code
(docs/observability.md). Checked on the records themselves and on the JSON line the service writes.
"""

from __future__ import annotations

import json
import logging

import pytest

from helpers import crashing, failing, new_job
from jobservice.application import Dispatcher
from jobservice.server import JsonFormatter

SECRET_PARAM = "param-value-that-must-not-be-logged"


def events(caplog, job_id: str | None = None) -> list[logging.LogRecord]:
    return [r for r in caplog.records
            if getattr(r, "event", "").startswith("job.") and (job_id is None or r.job_id == job_id)]


def submit(dispatcher: Dispatcher, key: str = "ev-1"):
    return dispatcher.submit("fake", {"text": SECRET_PARAM}, idempotency_key=key, correlation_id="corr-ev").job


def test_successful_job_logs_created_started_and_finished_done(dispatcher, caplog):
    # Arrange
    caplog.set_level(logging.DEBUG)
    # Act
    job = submit(dispatcher)
    # Assert
    recorded = events(caplog, job.id)
    assert [r.event for r in recorded] == ["job.created", "job.started", "job.finished"]
    finished = recorded[-1]
    assert finished.levelno == logging.INFO
    assert (finished.operation, finished.outcome, finished.error_code) == ("fake", "done", None)
    assert finished.correlation_id == "corr-ev" and finished.tool_version == "fake/1"
    assert finished.duration_ms >= 0


def test_foreseen_refusal_is_a_warning_with_its_error_code(dispatcher, fake_tool, caplog):
    caplog.set_level(logging.DEBUG)
    fake_tool.behaviour = failing("WEATHER_SERVICE_UNAVAILABLE")
    job = submit(dispatcher)
    started, finished = events(caplog, job.id)[1:]
    assert started.event == "job.started"
    assert finished.event == "job.finished" and finished.levelno == logging.WARNING
    assert (finished.outcome, finished.error_code) == ("error", "WEATHER_SERVICE_UNAVAILABLE")


def test_crash_of_a_tool_is_an_error_event_with_tool_internal_error(dispatcher, fake_tool, caplog):
    caplog.set_level(logging.DEBUG)
    fake_tool.behaviour = crashing(RuntimeError("boom"))
    job = submit(dispatcher)
    finished = events(caplog, job.id)[-1]
    assert finished.levelno == logging.ERROR
    assert (finished.outcome, finished.error_code) == ("error", "TOOL_INTERNAL_ERROR")


def test_replay_is_logged_and_runs_nothing(dispatcher, caplog):
    caplog.set_level(logging.DEBUG)
    job = submit(dispatcher, key="ev-replay")
    caplog.clear()
    again = submit(dispatcher, key="ev-replay")
    assert again.id == job.id
    assert [r.event for r in events(caplog)] == ["job.replayed"]


def test_job_left_running_by_a_stop_is_logged_as_interrupted(repo, registry, clock, caplog):
    # Arrange: a Job that a stopped process left in `running`
    caplog.set_level(logging.DEBUG)
    stuck = new_job(("start",))
    repo.add(stuck)
    # Act: the next start of the service recovers it
    Dispatcher(registry, repo, clock=clock).recover_interrupted()
    # Assert
    (interrupted,) = events(caplog)
    assert interrupted.event == "job.interrupted" and interrupted.levelno == logging.WARNING
    assert (interrupted.job_id, interrupted.outcome, interrupted.error_code) == (stuck.id, "error", "JOB_INTERRUPTED")


@pytest.mark.parametrize("behaviour, level, outcome",
                         [(None, "INFO", "done"), (failing("X_FAILED"), "WARNING", "error")])
def test_json_line_of_job_finished_has_time_level_job_operation_and_outcome(dispatcher, fake_tool, caplog,
                                                                          behaviour, level, outcome):
    caplog.set_level(logging.DEBUG)
    if behaviour is not None:
        fake_tool.behaviour = behaviour
    job = submit(dispatcher)
    line = json.loads(JsonFormatter().format(events(caplog, job.id)[-1]))
    assert line["ts"].endswith("+00:00") and line["level"] == level
    expected = ("job.finished", job.id, "fake", outcome)
    assert (line["event"], line["job_id"], line["operation"], line["outcome"]) == expected
    assert ("error_code" in line) and (line["error_code"] == ("X_FAILED" if outcome == "error" else None))


def test_params_and_results_never_reach_the_log(dispatcher, caplog):
    caplog.set_level(logging.DEBUG)
    submit(dispatcher)  # FakeTool echoes the params into the result
    for record in caplog.records:
        assert SECRET_PARAM not in JsonFormatter().format(record)
