"""Running the service: a threaded WSGI server from the standard library + JSON logs.

Configuration comes from environment variables (README "Запуск сервиса"):
    JOBSERVICE_DATABASE_URL  postgresql://user:password@host:5432/db  (Practice 7; wins over JOBSERVICE_DB)
    JOBSERVICE_DB         path to the SQLite file          (default: var/jobservice.db)
    JOBSERVICE_HOST       interface to listen on            (default: 127.0.0.1)
    JOBSERVICE_PORT       port                              (default: 8000)
    JOBSERVICE_LOG_LEVEL  DEBUG / INFO / WARNING / ERROR    (default: INFO)
"""

from __future__ import annotations

import json
import logging
import os
import signal
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from socketserver import ThreadingMixIn
from typing import Any
from wsgiref.simple_server import ServerHandler, WSGIRequestHandler, WSGIServer, make_server

from jobservice.application.observability import ContextFilter, redact, register_secret

_STANDARD_RECORD_FIELDS = set(vars(logging.makeLogRecord({}))) | {"message", "asctime"}


@dataclass(frozen=True)
class Settings:
    db_path: str = "var/jobservice.db"
    host: str = "127.0.0.1"
    port: int = 8000
    log_level: str = "INFO"
    database_url: str | None = field(default=None, repr=False)  # repr=False: the URL holds the password

    @property
    def target(self) -> str:
        """The database the service uses: the PostgreSQL URL if set, else the SQLite file (ADR-0008)."""
        return self.database_url or self.db_path

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            database_url=os.environ.get("JOBSERVICE_DATABASE_URL") or None,
            db_path=os.environ.get("JOBSERVICE_DB", cls.db_path),
            host=os.environ.get("JOBSERVICE_HOST", cls.host),
            port=int(os.environ.get("JOBSERVICE_PORT", cls.port)),
            log_level=os.environ.get("JOBSERVICE_LOG_LEVEL", cls.log_level).upper(),
        )


class JsonFormatter(logging.Formatter):
    """One JSON object per line; `extra={...}` fields (correlation_id, job_id, status ...) are kept."""

    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        entry.update({k: v for k, v in vars(record).items() if k not in _STANDARD_RECORD_FIELDS})
        if record.exc_info:
            entry["exception"] = self.formatException(record.exc_info)  # logs only, never the HTTP response
        # Last line of defence (item 7.2): a registered secret is masked wherever it slipped in, a traceback too.
        return redact(json.dumps(entry, ensure_ascii=False, default=str))


# Environment variables whose values must never appear in the log (docs/observability.md, section 3).
SECRET_ENV_VARS = ("OWM_API_KEY",)


def protect_secrets(environ: Any = None) -> None:
    """Register the keys listed above. The database password is NOT masked this way: a local password is often a
    plain word ("jobservice") that would be masked everywhere; it never reaches the log because the URL is only
    ever logged through `storage.describe`, which drops it, and driver messages do not contain it."""
    env = os.environ if environ is None else environ
    for name in SECRET_ENV_VARS:
        register_secret(env.get(name))


def log_handler(stream: Any = None) -> logging.Handler:
    """The service's handler: JSON lines + the request / Job context of every record (docs/observability.md)."""
    handler = logging.StreamHandler(stream if stream is not None else sys.stderr)
    handler.setFormatter(JsonFormatter())
    handler.addFilter(ContextFilter())
    return handler


def configure_logging(level: str) -> None:
    root = logging.getLogger()
    root.handlers[:] = [log_handler()]
    root.setLevel(level)


class _ThreadingWSGIServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True  # a hanging client does not block shutdown


class _ServerHandler(ServerHandler):
    server_software = "jobservice"  # the stdlib default advertises "WSGIServer/0.2 CPython/3.x.y"


class _QuietHandler(WSGIRequestHandler):
    """Same as the stdlib handler, but: no Python version in `Server`, no plain-text access log."""

    server_version = "jobservice"
    sys_version = ""

    def handle(self) -> None:  # copy of WSGIRequestHandler.handle with our ServerHandler
        self.raw_requestline = self.rfile.readline(65537)
        if len(self.raw_requestline) > 65536:
            self.requestline = self.request_version = self.command = ""
            self.send_error(414)
            return
        if not self.parse_request():
            return
        handler = _ServerHandler(self.rfile, self.wfile, self.get_stderr(), self.get_environ(), multithread=True)
        handler.request_handler = self
        handler.run(self.server.get_app())

    def log_message(self, format: str, *args: Any) -> None:  # access log is written by the app as JSON
        pass


def make_http_server(app: Any, host: str, port: int) -> WSGIServer:
    return make_server(host, port, app, server_class=_ThreadingWSGIServer, handler_class=_QuietHandler)


def _stop_on_sigterm(signum: int, frame: Any) -> None:
    raise KeyboardInterrupt


def serve(settings: Settings) -> None:
    from jobservice.bootstrap import build_app  # imported here: `migrate` must work without building the app
    from jobservice.infrastructure.storage import describe

    protect_secrets()
    configure_logging(settings.log_level)
    log = logging.getLogger("jobservice.server")
    app = build_app(settings.target)  # checks migrations, runs restart recovery before the socket opens
    server = make_http_server(app, settings.host, settings.port)
    log.info("listening", extra={"host": settings.host, "port": server.server_port, "db": describe(settings.target)})
    signal.signal(signal.SIGTERM, _stop_on_sigterm)  # `docker compose stop` sends SIGTERM: stop like on Ctrl-C
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("stopping")
    finally:
        server.server_close()
