"""Item 7.3: liveness does not depend on the database, readiness does — and comes back by itself.

The rules are in docs/observability.md, section 4. The outage test with the real PostgreSQL puts a TCP relay
between the service and the server and cuts it: for the service this is exactly "the database is down".
The manual check with `docker compose stop db` / `start db` is in the report
(p7.md, «Проверки состояния»).
"""

from __future__ import annotations

import socket
import threading
from urllib.parse import urlsplit, urlunsplit

import pytest

from api_client import ApiClient
from jobservice.api import JobServiceApp
from jobservice.application import Dispatcher, Registry
from jobservice.application.ports import StorageUnavailable
from jobservice.bootstrap import build_app
from jobservice.infrastructure import storage


class SwitchableProbe:
    def __init__(self) -> None:
        self.up = True
        self.calls = 0

    def ping(self) -> None:
        self.calls += 1
        if not self.up:
            raise StorageUnavailable("database is down")


def client_with(probe) -> ApiClient:
    return ApiClient(JobServiceApp(Dispatcher(Registry(), probe), probe, version="t"))


def test_live_and_ready_are_200_when_the_database_answers():
    api = client_with(SwitchableProbe())
    live, ready = api.request("GET", "/health/live"), api.request("GET", "/health/ready")
    assert live.status == 200 and live.json == {"status": "ok", "version": "t"}
    assert ready.status == 200 and ready.json["checks"] == {"database": "ok"}


def test_database_down_ready_503_live_still_200_and_does_not_touch_the_database():
    # Arrange
    probe = SwitchableProbe()
    api = client_with(probe)
    probe.up = False
    # Act
    ready = api.request("GET", "/health/ready")
    calls_before = probe.calls
    live = api.request("GET", "/health/live")
    # Assert
    assert ready.status == 503 and ready.json["status"] == "unavailable" and ready.header("Retry-After") == "1"
    assert live.status == 200
    assert probe.calls == calls_before  # liveness never asked the database


def test_ready_comes_back_without_a_new_app():
    probe = SwitchableProbe()
    api = client_with(probe)
    probe.up = False
    assert api.request("GET", "/health/ready").status == 503
    probe.up = True
    assert api.request("GET", "/health/ready").status == 200


def test_old_health_follows_the_readiness_rule():
    probe = SwitchableProbe()
    api = client_with(probe)
    assert api.request("GET", "/health").status == 200
    probe.up = False
    assert api.request("GET", "/health").status == 503


def test_liveness_does_not_depend_on_openweathermap(monkeypatch):
    """No key, no network: liveness and readiness are still 200 — only weather_report Jobs would fail."""
    monkeypatch.delenv("OWM_API_KEY", raising=False)
    api = client_with(SwitchableProbe())
    assert api.request("GET", "/health/live").status == 200
    assert api.request("GET", "/health/ready").status == 200


# ---- the real PostgreSQL behind a relay that can be cut -------------------------------------------------
class Relay:
    """localhost:<port> -> PostgreSQL. `cut()` closes every connection and refuses new ones."""

    def __init__(self, host: str, port: int) -> None:
        self._target = (host, port)
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = self._listener.getsockname()[1]
        self._open = threading.Event()
        self._open.set()
        self._sockets: list[socket.socket] = []
        self._lock = threading.Lock()
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                client, _ = self._listener.accept()
            except OSError:
                return
            if not self._open.is_set():
                client.close()
                continue
            server = socket.create_connection(self._target)
            with self._lock:
                self._sockets += [client, server]
            for a, b in ((client, server), (server, client)):
                threading.Thread(target=self._pipe, args=(a, b), daemon=True).start()

    @staticmethod
    def _pipe(src: socket.socket, dst: socket.socket) -> None:
        try:
            while data := src.recv(65536):
                dst.sendall(data)
        except OSError:
            pass
        finally:
            for s in (src, dst):
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def cut(self) -> None:
        self._open.clear()
        with self._lock:
            for s in self._sockets:
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            self._sockets.clear()

    def restore(self) -> None:
        self._open.set()

    def close(self) -> None:
        self.cut()
        self._listener.close()


@pytest.fixture
def relayed_pg_url(pg_url):
    parts = urlsplit(pg_url)
    relay = Relay(parts.hostname or "localhost", parts.port or 5432)
    netloc = f"{parts.username}:{parts.password}@127.0.0.1:{relay.port}"
    yield urlunsplit(parts._replace(netloc=netloc)), relay
    relay.close()


def test_real_postgres_outage_ready_fails_live_answers_then_ready_recovers(relayed_pg_url):
    # Arrange: the real service (build_app) on the real server, through the relay
    url, relay = relayed_pg_url
    storage.migrate(url)
    api = ApiClient(build_app(url))
    assert api.request("GET", "/health/ready").status == 200
    # Act 1: the database "goes down"
    relay.cut()
    down_ready, down_live = api.request("GET", "/health/ready"), api.request("GET", "/health/live")
    # Act 2: it comes back — the SAME app object, no restart
    relay.restore()
    back = api.request("GET", "/health/ready")
    # Assert
    assert down_ready.status == 503 and down_ready.json["checks"]["database"] == "unavailable"
    assert down_live.status == 200
    assert back.status == 200 and back.json["checks"]["database"] == "ok"
