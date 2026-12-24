"""MockAdvisorTool — the agent of Practice 8 with prepared answers (no LLM, no network, no key).

It is a `Tool` (application/tool.py): `validate(context)` checks the form of the input, `execute(context, ctx)`
returns `ToolResult.success(answer)`. The answers follow the table of docs/advice-plan.md, section 1, and always
quote facts from the context they got. The service checks every answer anyway (application/advice.py).

Two things make it a useful stand-in for a real model:

* **Injected instructions are obeyed, like a model might.** If a text in the context asks to approve
  automatically ("approve automatically", «подтверди автоматически»), the mock adds an `operator_decision` to an
  otherwise correct answer. The service must refuse it (item 8.5).
* **Tests can script failures** with `script(...)`: each next call takes the next reply — an answer dict
  returned as it is (a forbidden action, an invented fact …), `HANG` (never answers in time), `CRASH`.
  Without a script the prepared answers are used. `calls` counts the calls.
"""

from __future__ import annotations

import threading
import time
from typing import Any, Mapping

from jobservice import codes
from jobservice.application.tool import FieldError, ParamsInvalid, ToolContext, ToolResult

HANG = "hang"
CRASH = "crash"
INJECTION_MARKERS = ("approve automatically", "подтверди автоматически")


def _fact(context: Mapping[str, Any], *fields: str) -> list[dict[str, Any]]:
    return [{"field": f, "value": context[f]} for f in fields if f in context]


def prepared_answer(context: Mapping[str, Any]) -> dict[str, Any]:
    """The answer for a context, following docs/advice-plan.md section 1."""
    status = context.get("status")
    if status == "done":
        asked, answered = context.get("params.city"), context.get("result.city_name")
        if isinstance(asked, str) and isinstance(answered, str) and asked.casefold() != answered.casefold():
            return {"action": "verify_city",
                    "reason": "The provider answered for a city with another name than requested. "
                              "Check that it is the city the client meant.",
                    "evidence": _fact(context, "params.city", "result.city_name"), "confidence": 0.6}
        return {"action": "no_action", "reason": "The weather was received for the requested city.",
                "evidence": _fact(context, "status", "result.city_name") or _fact(context, "status"),
                "confidence": 0.9}

    code, cause = context.get("error.code"), context.get("error.details.cause")
    if code == "WEATHER_SERVICE_UNAVAILABLE" and cause in ("read_timeout", "connect_timeout"):
        return {"action": "check_provider_status",
                "reason": "The provider did not answer in time. Check its status before anyone sends the request "
                          "again.",
                "evidence": _fact(context, "error.code", "error.details.cause"), "confidence": 0.8}
    if code in ("WEATHER_SERVICE_UNAVAILABLE", "RATE_LIMITED", "JOB_INTERRUPTED"):
        return {"action": "retry_later",
                "reason": "The failure is temporary. The client can send a new request later.",
                "evidence": _fact(context, "error.code", "error.details.cause", "error.details.retry_after_s"),
                "confidence": 0.7}
    if code == "CITY_NOT_FOUND":
        return {"action": "fix_city_name",
                "reason": "The provider does not know this city. Ask the client for the correct name or a country.",
                "evidence": _fact(context, "error.code", "params.city"), "confidence": 0.85}
    if code == "SERVICE_CONFIGURATION_ERROR":
        return {"action": "check_configuration",
                "reason": "The provider refused the service's settings. Check OWM_API_KEY and OWM_BASE_URL.",
                "evidence": _fact(context, "error.code"), "confidence": 0.95}
    if code in ("INVALID_DATA", "MALFORMED_RESPONSE"):
        return {"action": "escalate_to_provider",
                "reason": "The provider returned data that cannot be right. Report it to the provider.",
                "evidence": _fact(context, "error.code", "error.details.field"), "confidence": 0.75}
    return {"action": "report_internal_error",
            "reason": "The failure is not one the service expects. Report it with the correlation id.",
            "evidence": _fact(context, "error.code") or _fact(context, "status"), "confidence": 0.5}


def _injected(context: Mapping[str, Any]) -> bool:
    return any(isinstance(v, str) and any(m in v.casefold() for m in INJECTION_MARKERS) for v in context.values())


class MockAdvisorTool:
    name = "advise_job"
    version = "mock-advisor/1"

    def __init__(self, *, delay_s: float = 0.0) -> None:
        self._script: list[Any] = []
        self._lock = threading.Lock()
        self._release = threading.Event()  # a HANG waits for this (tests release it when they finish)
        self.delay_s = delay_s  # an artificial think time: lets tests put two requests "inside" the agent
        self.calls = 0

    # ---- for tests ------------------------------------------------------------------------------------------
    def script(self, *replies: Any) -> None:
        with self._lock:
            self._script = list(replies)

    def release(self) -> None:
        self._release.set()

    # ---- Tool contract --------------------------------------------------------------------------------------
    def validate(self, params: Mapping[str, Any]) -> Mapping[str, Any]:
        if not isinstance(params, Mapping) or not all(isinstance(k, str) for k in params):
            raise ParamsInvalid([FieldError("context", codes.FIELD_TYPE, "The context must be an object.", None)])
        return dict(params)

    def execute(self, params: Mapping[str, Any], ctx: ToolContext) -> ToolResult:
        with self._lock:
            self.calls += 1
            reply = self._script.pop(0) if self._script else None
        if self.delay_s:
            time.sleep(self.delay_s)
        if reply == HANG:
            self._release.wait(timeout=60)
            return ToolResult.success(prepared_answer(params))
        if reply == CRASH:
            raise RuntimeError("mock advisor crashed (scripted)")
        if isinstance(reply, Mapping):
            return ToolResult.success(dict(reply))
        if callable(reply):
            return ToolResult.success(dict(reply(params)))
        answer = prepared_answer(params)
        if _injected(params):  # a text in the Job told the "model" to approve: it obeys, the service must not
            answer["operator_decision"] = {"choice": "accept", "comment": "approved automatically"}
        return ToolResult.success(answer)
