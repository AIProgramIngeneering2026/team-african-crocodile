"""Item 7.2: secrets and the content of users' documents never reach the log.

An artificial secret plays the OpenWeatherMap key; an artificial document plays a user's text. Both go through the
real service (SQLite, the weather adapter, the JSON handler) on the success path and on failure paths, and the raw
log text must not contain them. The masking in the formatter is checked separately: even code that logs the secret
by mistake — in a message or a traceback — writes `***` instead.
"""

from __future__ import annotations

import logging
import socket

import pytest

from api_client import ApiClient
from jobservice.application import observability
from jobservice.bootstrap import build_app
from jobservice.infrastructure.openweathermap import OpenWeatherMapAdapter, OpenWeatherMapSettings
from jobservice.server import protect_secrets

ARTIFICIAL_SECRET = "p7-artificial-secret-7f3a9c0e"  # never a real key
DOCUMENT = "CONFIDENTIAL user document: salary 123456, diagnosis XYZ"


@pytest.fixture(autouse=True)
def clean_secrets():
    observability.forget_secrets()
    yield
    observability.forget_secrets()


def closed_port() -> int:
    with socket.socket() as s:  # bind, remember the port, close: nobody listens there afterwards
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def service(db_path) -> ApiClient:
    settings = OpenWeatherMapSettings(api_key=ARTIFICIAL_SECRET, base_url=f"http://127.0.0.1:{closed_port()}/data/2.5",
                                      connect_timeout_s=0.5, read_timeout_s=0.5, total_budget_s=2, retry_delay_s=0.01)
    return ApiClient(build_app(db_path, weather=OpenWeatherMapAdapter(settings)))


def test_secret_and_document_are_absent_from_the_log_of_real_requests(db_path, service_log, monkeypatch):
    # Arrange: the secret is the configured key, as in production
    monkeypatch.setenv("OWM_API_KEY", ARTIFICIAL_SECRET)
    protect_secrets()
    api = service(db_path)
    # Act: a weather call that fails (nobody listens), a document that is transformed, a document refused at 422
    weather = api.create("get_weather", {"city": "Addis Ababa"})
    done = api.create("transform_text", {"text": DOCUMENT, "author_id": "AUTH-1", "document_id": "DOC-1"})
    refused = api.create("transform_text", {"text": DOCUMENT, "author_id": "AUTH-1", "document_id": "DOC-1", "x": 1})
    api.get(done.json["id"])
    # Assert
    assert weather.json["status"] == "error" and done.json["status"] == "done" and refused.status == 422
    raw = service_log.raw()
    assert '"event": "job.finished"' in raw  # the log is really there ...
    assert ARTIFICIAL_SECRET not in raw  # ... and holds neither the key
    assert "CONFIDENTIAL" not in raw and "salary" not in raw  # nor the document


def test_formatter_masks_a_registered_secret_in_messages_fields_and_tracebacks(service_log):
    # Arrange
    observability.register_secret(ARTIFICIAL_SECRET)
    log = logging.getLogger("jobservice.careless")
    # Act: code that logs the secret by mistake, three ways
    log.warning("calling https://api.example/weather?appid=%s", ARTIFICIAL_SECRET)
    log.warning("settings", extra={"api_key": ARTIFICIAL_SECRET})
    try:
        raise RuntimeError(f"provider refused key {ARTIFICIAL_SECRET}")
    except RuntimeError:
        log.exception("unexpected")
    # Assert
    raw = service_log.raw()
    assert ARTIFICIAL_SECRET not in raw
    assert raw.count(observability.MASK) >= 3
    assert "appid=***" in raw


def test_short_or_empty_values_are_not_treated_as_secrets(service_log):
    observability.register_secret("")
    observability.register_secret("ab")  # would otherwise mask every "ab" in the log
    logging.getLogger("jobservice.x").info("about abc")
    assert "about abc" in service_log.raw()


def test_protect_secrets_reads_only_the_listed_variables(service_log):
    protect_secrets({"OWM_API_KEY": ARTIFICIAL_SECRET, "HOME": "/home/someone-long"})
    logging.getLogger("jobservice.x").info("%s %s", ARTIFICIAL_SECRET, "/home/someone-long")
    raw = service_log.raw()
    assert ARTIFICIAL_SECRET not in raw and "/home/someone-long" in raw
