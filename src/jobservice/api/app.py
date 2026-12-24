"""HTTP API — a thin WSGI layer over the Dispatcher (Practice 4).

The contract is `docs/api/openapi.yaml` (contract-first). This module only:
  * routes the documented operations (`ROUTES`, checked against openapi.yaml by tests);
  * applies the HTTP-only checks in the contract's order: media type (415), body size (413),
    Idempotency-Key (400), JSON shape (400) — everything after that is decided by the Dispatcher;
  * maps errors to status codes in ONE table (`STATUS_BY_CODE`) and ONE body format (`ErrorResponse`);
  * never returns a stack trace, a file path or SQL: unexpected failures are logged under the correlation id
    and answered with `500 INTERNAL_ERROR`.

Job rules stay in `domain.job`, the scenario stays in the Dispatcher. Plain WSGI from the standard library:
the service has no third-party runtime dependency (ADR-0006).
"""

from __future__ import annotations

import json
import logging
import re
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping

from jobservice import codes
from jobservice.api.dto import analysis_to_dto, error_body, job_to_dto
from jobservice.application.analysis import AnalysisService
from jobservice.application.dispatcher import Dispatcher, check_idempotency_key
from jobservice.application.errors import ApplicationError, MalformedRequest
from jobservice.application.observability import correlation_scope
from jobservice.application.ports import JobStateConflict, StorageProbe, StorageUnavailable
from jobservice.domain.job import InvalidJobTransition

logger = logging.getLogger("jobservice.api")

MAX_BODY_BYTES = 64 * 1024  # card K7, openapi.yaml "Limits"
_CORRELATION_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_ENVELOPE_FIELDS = {"operation", "params"}

# One table for the whole service: error code -> HTTP status (lecture 104, "История: разные коды").
STATUS_BY_CODE: Mapping[str, int] = {
    codes.MALFORMED_REQUEST: 400,
    codes.IDEMPOTENCY_KEY_REQUIRED: 400,
    codes.JOB_NOT_FOUND: 404,
    codes.ROUTE_NOT_FOUND: 404,
    codes.METHOD_NOT_ALLOWED: 405,
    codes.IDEMPOTENCY_KEY_REUSED: 409,
    codes.INVALID_JOB_TRANSITION: 409,
    codes.JOB_NOT_FINISHED: 409,
    codes.DECISION_CONFLICT: 409,
    codes.PROPOSAL_NOT_FOUND: 404,
    codes.ANALYSIS_NOT_SUPPORTED: 422,
    codes.AGENT_UNAVAILABLE: 502,
    codes.AGENT_RESPONSE_INVALID: 502,
    codes.AGENT_TIMEOUT: 504,
    codes.PAYLOAD_TOO_LARGE: 413,
    codes.UNSUPPORTED_MEDIA_TYPE: 415,
    codes.UNKNOWN_OPERATION: 422,
    codes.VALIDATION_ERROR: 422,
    codes.INTERNAL_ERROR: 500,
    codes.STORAGE_UNAVAILABLE: 503,
}

_REASONS = {
    200: "OK", 201: "Created", 400: "Bad Request", 404: "Not Found", 405: "Method Not Allowed",
    409: "Conflict", 413: "Payload Too Large", 415: "Unsupported Media Type", 422: "Unprocessable Entity",
    500: "Internal Server Error", 502: "Bad Gateway", 503: "Service Unavailable", 504: "Gateway Timeout",
}


class HttpError(Exception):
    """An error found by the HTTP layer itself, before the Dispatcher is called."""

    def __init__(self, code: str, message: str, details: Mapping[str, Any] | None = None,
                 headers: Mapping[str, str] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details
        self.headers = dict(headers or {})


@dataclass(frozen=True)
class Response:
    status: int
    body: Any
    headers: Mapping[str, str]
    job_id: str | None = None  # the Job this request created, replayed or read: goes to the access log (7.2)
    proposal_id: str | None = None  # the proposal this request created, read or decided (8.6)


@dataclass(frozen=True)
class Route:
    method: str
    template: str  # as written in openapi.yaml, e.g. /jobs/{job_id}
    pattern: re.Pattern[str]
    handler_name: str


def _route(method: str, template: str, handler_name: str) -> Route:
    regex = "^" + re.sub(r"\{[a-z_]+\}", r"([^/]+)", template) + "$"
    return Route(method, template, re.compile(regex), handler_name)


ROUTES: tuple[Route, ...] = (
    _route("POST", "/jobs", "create_job"),
    _route("GET", "/jobs/{job_id}", "get_job"),
    _route("POST", "/jobs/{job_id}/analysis", "request_analysis"),
    _route("GET", "/jobs/{job_id}/analysis", "get_analysis"),
    _route("POST", "/proposals/{proposal_id}/decision", "decide"),
    _route("GET", "/health", "health"),
    _route("GET", "/health/live", "health_live"),
    _route("GET", "/health/ready", "health_ready"),
)


class JobServiceApp:
    """WSGI application. Create it with the composition root (`bootstrap.build_app`)."""

    def __init__(self, dispatcher: Dispatcher, storage: StorageProbe, *, version: str,
                 analysis: AnalysisService | None = None) -> None:
        self._dispatcher = dispatcher
        self._storage = storage
        self._version = version
        self._analysis = analysis  # Practice 8; an app built without it answers its routes with 404

    # ---- WSGI entry point -------------------------------------------------------------------------
    def __call__(self, environ: dict[str, Any], start_response: Callable[..., Any]) -> Iterable[bytes]:
        started = time.monotonic()
        correlation_id = self._correlation_id(environ)  # one per HTTP request (item 7.2)
        method = environ.get("REQUEST_METHOD", "GET").upper()
        path = environ.get("PATH_INFO", "") or "/"
        with correlation_scope(correlation_id):  # every record of this request carries the id
            try:
                response = self._dispatch(method, path, environ, correlation_id)
            except Exception as exc:  # noqa: BLE001 — every failure becomes the unified error body
                response = self._error_response(exc, correlation_id, method, path)
            self._log_request(method, path, response, correlation_id, started)

        payload = json.dumps(response.body, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "Content-Length": str(len(payload)),
            "X-Correlation-Id": correlation_id,
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            **response.headers,
        }
        start_response(f"{response.status} {_REASONS.get(response.status, '')}".strip(), list(headers.items()))
        return [payload]

    @staticmethod
    def _log_request(method: str, path: str, response: Response, correlation_id: str, started: float) -> None:
        extra: dict[str, Any] = {
            "event": "http.request",
            "correlation_id": correlation_id,
            "method": method,
            "path": path,
            "status": response.status,
            "duration_ms": round((time.monotonic() - started) * 1000, 1),
        }
        if response.job_id is not None:
            extra["job_id"] = response.job_id
        if response.proposal_id is not None:
            extra["proposal_id"] = response.proposal_id
        logger.info("%s %s -> %s", method, path, response.status, extra=extra)

    # ---- routing ----------------------------------------------------------------------------------
    def _dispatch(self, method: str, path: str, environ: dict[str, Any], correlation_id: str) -> Response:
        allowed: list[str] = []
        for route in ROUTES:
            match = route.pattern.fullmatch(path)  # not match: "$" also matches before a trailing "\n"
            if not match:
                continue
            if route.method == method:
                handler = getattr(self, route.handler_name)
                return handler(environ, correlation_id, *match.groups())
            allowed.append(route.method)
        if allowed:
            raise HttpError(
                codes.METHOD_NOT_ALLOWED,
                f"Method {method} is not allowed here.",
                {"allowed_methods": sorted(allowed)},
                headers={"Allow": ", ".join(sorted(allowed))},
            )
        raise HttpError(codes.ROUTE_NOT_FOUND, "No such endpoint. See docs/api/openapi.yaml.")

    # ---- POST /jobs -------------------------------------------------------------------------------
    def create_job(self, environ: dict[str, Any], correlation_id: str) -> Response:
        # Order of checks = openapi.yaml, POST /jobs description, steps 1–4.
        self._require_json(environ)
        raw = self._read_body(environ)
        check_idempotency_key(environ.get("HTTP_IDEMPOTENCY_KEY"))
        operation, params = self._parse_envelope(raw)

        outcome = self._dispatcher.submit(
            operation, params, idempotency_key=environ["HTTP_IDEMPOTENCY_KEY"], correlation_id=correlation_id
        )
        headers = {"Location": f"/jobs/{outcome.job.id}"}
        if outcome.replayed:
            headers["Idempotent-Replayed"] = "true"
            return Response(200, job_to_dto(outcome.job), headers, job_id=outcome.job.id)
        return Response(201, job_to_dto(outcome.job), headers, job_id=outcome.job.id)

    # ---- GET /jobs/{job_id} -----------------------------------------------------------------------
    def get_job(self, environ: dict[str, Any], correlation_id: str, job_id: str) -> Response:
        job = self._dispatcher.get(job_id)
        return Response(200, job_to_dto(job), {}, job_id=job.id)

    # ---- operator advice (Practice 8, docs/advice-contract.md) -------------------------------------------
    def _advice(self) -> AnalysisService:
        if self._analysis is None:
            raise HttpError(codes.ROUTE_NOT_FOUND, "No such endpoint. See docs/api/openapi.yaml.")
        return self._analysis

    def request_analysis(self, environ: dict[str, Any], correlation_id: str, job_id: str) -> Response:
        """No body. Reading a Job (GET /jobs/{id}) never gets here: only this request asks the agent."""
        result = self._advice().request(job_id, correlation_id=correlation_id)
        if result.replayed:
            return Response(200, analysis_to_dto(result), {"Idempotent-Replayed": "true"},
                            job_id=result.proposal.job_id, proposal_id=result.proposal.id)
        return Response(201, analysis_to_dto(result), {}, job_id=result.proposal.job_id,
                        proposal_id=result.proposal.id)

    def get_analysis(self, environ: dict[str, Any], correlation_id: str, job_id: str) -> Response:
        result = self._advice().read(job_id)
        return Response(200, analysis_to_dto(result), {}, job_id=result.proposal.job_id,
                        proposal_id=result.proposal.id)

    def decide(self, environ: dict[str, Any], correlation_id: str, proposal_id: str) -> Response:
        service = self._advice()
        self._require_json(environ)
        body = self._parse_object(self._read_body(environ), "a JSON object {choice, comment, operator}")
        result = service.decide(proposal_id, body, correlation_id=correlation_id)
        headers = {"Idempotent-Replayed": "true"} if result.replayed else {}
        return Response(200 if result.replayed else 201, analysis_to_dto(result), headers,
                        job_id=result.proposal.job_id, proposal_id=result.proposal.id)

    # ---- GET /health/live, /health/ready, /health (docs/observability.md, section 4) ----------------
    def health_live(self, environ: dict[str, Any], correlation_id: str) -> Response:
        """Liveness: the process answers HTTP. Touches neither the database nor OpenWeatherMap: an outage of
        either must not make the orchestrator restart a healthy process (restarting would not fix them)."""
        return Response(200, {"status": "ok", "version": self._version}, {})

    def health_ready(self, environ: dict[str, Any], correlation_id: str) -> Response:
        """Readiness: requests can be served — the database answers and has our schema. A fresh connection
        every call, so readiness comes back by itself once the database is back. Not OpenWeatherMap: without it
        only `weather_report` fails (with a documented error), the rest of the service works."""
        try:
            self._storage.ping()
        except StorageUnavailable:
            body = {"status": "unavailable", "checks": {"database": "unavailable"}, "version": self._version}
            return Response(503, body, {"Retry-After": "1"})
        return Response(200, {"status": "ok", "checks": {"database": "ok"}, "version": self._version}, {})

    def health(self, environ: dict[str, Any], correlation_id: str) -> Response:
        """Kept for clients of Practices 4–6: the same rule as readiness."""
        return self.health_ready(environ, correlation_id)

    # ---- HTTP-only checks -------------------------------------------------------------------------
    @staticmethod
    def _require_json(environ: Mapping[str, Any]) -> None:
        media_type = str(environ.get("CONTENT_TYPE") or "").split(";", 1)[0].strip().lower()
        if media_type != "application/json":
            raise HttpError(codes.UNSUPPORTED_MEDIA_TYPE, "Content-Type must be application/json.",
                            {"received": media_type or None})

    @staticmethod
    def _read_body(environ: Mapping[str, Any]) -> bytes:
        declared = str(environ.get("CONTENT_LENGTH") or "").strip()
        if not declared:
            length = 0
        elif not declared.isdigit():
            raise MalformedRequest("Content-Length must be a non-negative integer.")
        else:
            length = int(declared)
        if length > MAX_BODY_BYTES:  # refuse before reading anything (card K7)
            raise HttpError(codes.PAYLOAD_TOO_LARGE, f"Request body exceeds {MAX_BODY_BYTES} bytes.",
                            {"limit_bytes": MAX_BODY_BYTES})
        return environ["wsgi.input"].read(length) if length else b""

    @staticmethod
    def _parse_envelope(raw: bytes) -> tuple[Any, Any]:
        body = JobServiceApp._parse_object(raw, "a JSON object {operation, params}")
        unknown = sorted(set(body) - _ENVELOPE_FIELDS)
        if unknown:
            raise MalformedRequest("Request body has fields other than operation and params.",
                                   {"unknown_fields": unknown[:20]})
        return body.get("operation"), body.get("params")

    @staticmethod
    def _parse_object(raw: bytes, expected: str = "a JSON object") -> dict[str, Any]:
        """The body as a JSON object, with the same strict rules for every endpoint that takes one."""
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise MalformedRequest("Request body is not valid UTF-8.", {"position": exc.start}) from exc
        try:
            body = json.loads(text, object_pairs_hook=_no_duplicate_keys, parse_constant=_no_constants)
        except json.JSONDecodeError as exc:
            raise MalformedRequest("Request body is not valid JSON.", {"position": exc.pos}) from exc
        except _BadJson as exc:
            raise MalformedRequest(str(exc)) from exc
        except RecursionError as exc:  # "[[[[..." 30 000 levels deep still fits in 64 KiB
            raise MalformedRequest("Request body is nested too deeply.") from exc
        except ValueError as exc:  # keep LAST: _BadJson is also a ValueError. E.g. an integer > 4300 digits
            raise MalformedRequest("Request body contains a value that cannot be read (number too long?).") from exc
        if not isinstance(body, dict):
            raise MalformedRequest(f"Request body must be {expected}.")
        return body

    # ---- errors -----------------------------------------------------------------------------------
    def _error_response(self, exc: Exception, correlation_id: str, method: str, path: str) -> Response:
        headers: dict[str, str] = {}
        if isinstance(exc, HttpError):
            code, message, details, headers = exc.code, exc.message, exc.details, exc.headers
        elif isinstance(exc, ApplicationError):
            code, message, details = exc.code, exc.message, exc.details
        elif isinstance(exc, (InvalidJobTransition, JobStateConflict)):
            logger.error("refused job transition: %s", exc, extra={"correlation_id": correlation_id})
            code, message, details = codes.INVALID_JOB_TRANSITION, "The Job cannot change to that state.", None
        elif isinstance(exc, StorageUnavailable):
            code = codes.STORAGE_UNAVAILABLE
            message = "Storage is not available. Retry later with the same Idempotency-Key."
            details = None
            headers = {"Retry-After": "1"}
        else:
            logger.exception("unexpected error in %s %s", method, path, extra={"correlation_id": correlation_id})
            code, message, details = (
                codes.INTERNAL_ERROR, "Unexpected error. Use the correlation id when reporting it.", None
            )
        status = STATUS_BY_CODE.get(code, 500)
        return Response(status, error_body(code, message, details, correlation_id), headers)

    @staticmethod
    def _correlation_id(environ: Mapping[str, Any]) -> str:
        supplied = environ.get("HTTP_X_CORRELATION_ID")
        if isinstance(supplied, str) and _CORRELATION_ID.fullmatch(supplied):
            return supplied
        return uuid.uuid4().hex[:12]  # invalid or missing -> our own; never echo arbitrary input to logs


class _BadJson(ValueError):
    pass


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:  # {"value": 1, "value": 2}: which one did the client mean? Refuse to guess.
            raise _BadJson(f"Duplicate field '{key[:50]}' in request body.")
        result[key] = value
    return result


def _no_constants(name: str) -> Any:
    raise _BadJson(f"'{name}' is not valid JSON.")
