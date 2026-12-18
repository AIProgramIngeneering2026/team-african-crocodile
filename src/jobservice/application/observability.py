"""Context of the log: which request and which Job a record belongs to (Practice 7, item 7.2).

* The HTTP layer opens `correlation_scope(id)` for every request; the Dispatcher opens `job_scope(job_id)` while a
  Tool runs. `ContextFilter`, installed on the service's log handler, copies both into EVERY record written inside
  the scope — by the Dispatcher, a Tool, the OpenWeatherMap adapter or the storage — unless the record already
  names them. So the id crosses the boundaries of processing without being passed to every function.
* The values live in `contextvars`: one request = one thread of the WSGI server, so requests never mix.
"""

from __future__ import annotations

import contextvars
import logging
from contextlib import contextmanager
from typing import Iterator

_correlation_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("correlation_id", default=None)
_job_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("job_id", default=None)


@contextmanager
def correlation_scope(correlation_id: str) -> Iterator[None]:
    token = _correlation_id.set(correlation_id)
    try:
        yield
    finally:
        _correlation_id.reset(token)


@contextmanager
def job_scope(job_id: str) -> Iterator[None]:
    token = _job_id.set(job_id)
    try:
        yield
    finally:
        _job_id.reset(token)


def current_correlation_id() -> str | None:
    return _correlation_id.get()


class ContextFilter(logging.Filter):
    """Adds `correlation_id` and `job_id` of the current scope to a record that does not have them."""

    def filter(self, record: logging.LogRecord) -> bool:
        if getattr(record, "correlation_id", None) is None and _correlation_id.get() is not None:
            record.correlation_id = _correlation_id.get()
        if getattr(record, "job_id", None) is None and _job_id.get() is not None:
            record.job_id = _job_id.get()
        return True
