"""Scripted HTTP transport, conservative retries and contract checks.

No sockets or external HTTP libraries are used. A suite is an ordered set of
synthetic scenarios; each scenario owns a response script and request.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "PUT", "DELETE"})
METHODS = SAFE_METHODS | {"POST", "PATCH"}
MAX_ATTEMPTS = 10
MAX_BACKOFF_MS = 600_000


class FixtureError(ValueError):
    """The input suite is malformed or uses unsupported features."""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise FixtureError(message)


def _integer(value: Any) -> bool:
    return type(value) is int


def _headers(value: Any, location: str) -> dict[str, str]:
    _require(isinstance(value, dict), f"{location}: headers must be an object")
    out: dict[str, str] = {}
    for key, val in value.items():
        _require(isinstance(key, str) and key.strip() != "" and isinstance(val, str),
                 f"{location}: header keys and values must be strings")
        normalized = key.lower()
        _require(normalized not in out, f"{location}: duplicate case-insensitive header")
        out[normalized] = val
    return out


@dataclass(frozen=True)
class Request:
    method: str
    path: str
    headers: dict[str, str]


@dataclass(frozen=True)
class Step:
    status: int | None
    error: str | None
    headers: dict[str, str]
    body: Any
    elapsed_ms: int


@dataclass(frozen=True)
class RetryBackoff:
    base_delay_ms: int = 0
    max_delay_ms: int = MAX_BACKOFF_MS
    respect_retry_after: bool = False


@dataclass(frozen=True)
class Scenario:
    name: str
    request: Request
    script: tuple[Step, ...]
    max_attempts: int
    expect: dict[str, Any]
    retry_backoff: RetryBackoff


def _parse_backoff(raw: Any, name: str) -> RetryBackoff:
    _require(isinstance(raw, dict) and set(raw) <= {"base_delay_ms", "max_delay_ms", "respect_retry_after"},
             f"{name}: invalid retry_backoff")
    base, cap = raw.get("base_delay_ms", 0), raw.get("max_delay_ms", MAX_BACKOFF_MS)
    respect = raw.get("respect_retry_after", False)
    _require(_integer(base) and _integer(cap) and 0 <= base <= cap <= MAX_BACKOFF_MS,
             f"{name}: require 0 <= base_delay_ms <= max_delay_ms <= {MAX_BACKOFF_MS}")
    _require(type(respect) is bool, f"{name}: respect_retry_after must be boolean")
    return RetryBackoff(base, cap, respect)


def _retry_delay(step: Step, policy: RetryBackoff, retry_index: int) -> int:
    delay = min(policy.base_delay_ms * 2**retry_index, policy.max_delay_ms)
    if policy.respect_retry_after and step.status in (429, 503):
        value = step.headers.get("retry-after", "").strip()
        # Offline simulation supports only delta-seconds, not HTTP-date.
        if value.isascii() and value.isdecimal():
            # Strip leading zeroes and saturate before int conversion.
            digits = value.lstrip("0") or "0"
            hinted = (policy.max_delay_ms if len(digits) > 6
                      else min(int(digits) * 1000, policy.max_delay_ms))
            delay = max(delay, hinted)
    return delay


def _schema_check(schema: Any, path: str = "schema") -> None:
    _require(isinstance(schema, dict), f"{path}: expected an object")
    allowed = {"type", "required", "properties", "items", "additionalProperties"}
    _require(not set(schema) - allowed, f"{path}: unsupported schema keyword")
    kind = schema.get("type")
    _require(kind in ("object", "array", "string", "integer", "number", "boolean", "null"),
             f"{path}: missing or unsupported type")
    _require(kind == "object" or not (set(schema) & {"required", "properties", "additionalProperties"}),
             f"{path}: object keywords require object type")
    _require(kind == "array" or "items" not in schema, f"{path}: items requires array type")
    if kind == "object":
        props = schema.get("properties", {})
        req = schema.get("required", [])
        _require(isinstance(props, dict) and all(isinstance(k, str) for k in props),
                 f"{path}: properties must be an object")
        _require(isinstance(req, list) and all(isinstance(k, str) for k in req),
                 f"{path}: required must be an array of strings")
        _require(len(req) == len(set(req)), f"{path}: duplicate required fields")
        if "additionalProperties" in schema:
            _require(type(schema["additionalProperties"]) is bool,
                     f"{path}: additionalProperties must be boolean")
        for key, child in props.items():
            _schema_check(child, f"{path}.properties.{key}")
    if kind == "array" and "items" in schema:
        _schema_check(schema["items"], f"{path}.items")


def _validate_expect(expect: Any, name: str) -> dict[str, Any]:
    _require(isinstance(expect, dict) and bool(expect), f"{name}: expect must be a non-empty object")
    allowed = {"status", "error", "attempts", "max_elapsed_ms", "headers", "schema", "body_equals"}
    _require(not set(expect) - allowed, f"{name}: unsupported assertion")
    _require(("status" in expect) != ("error" in expect),
             f"{name}: assert exactly one of status or error")
    if "status" in expect:
        _require(_integer(expect["status"]) and 100 <= expect["status"] <= 599,
                 f"{name}: status must be 100–599")
    else:
        _require(expect["error"] in ("timeout", "connection"), f"{name}: unsupported error")
        _require(not (set(expect) & {"headers", "schema", "body_equals"}),
                 f"{name}: cannot assert response properties after transport error")
    for key in ("attempts", "max_elapsed_ms"):
        if key in expect:
            _require(_integer(expect[key]) and expect[key] >= (1 if key == "attempts" else 0),
                     f"{name}: invalid {key}")
    if "headers" in expect:
        _headers(expect["headers"], name)
    if "schema" in expect:
        _schema_check(expect["schema"])
    return expect


def parse_suite(suite: Any) -> list[Scenario]:
    _require(isinstance(suite, dict) and set(suite) <= {"version", "scenarios"},
             "suite must be an object with version and scenarios")
    _require(type(suite.get("version")) is int and suite["version"] == 1,
             "suite version must be 1")
    raw = suite.get("scenarios")
    _require(isinstance(raw, list) and bool(raw), "scenarios must be a non-empty array")
    scenarios = []
    names: set[str] = set()
    for item in raw:
        _require(isinstance(item, dict) and set(item) <= {"name", "request", "script", "max_attempts", "expect", "retry_backoff"},
                 "invalid scenario object")
        name = item.get("name")
        _require(isinstance(name, str) and bool(name.strip()), "scenario needs a name")
        _require(name not in names, f"{name}: duplicate scenario name")
        names.add(name)
        req = item.get("request")
        _require(isinstance(req, dict) and set(req) <= {"method", "path", "headers"}, f"{name}: invalid request")
        method, path = req.get("method"), req.get("path")
        _require(isinstance(method, str) and method in METHODS, f"{name}: unsupported request method")
        _require(isinstance(path, str) and path.startswith("/") and not path.startswith("//"),
                 f"{name}: request path must begin with a single slash")
        headers = _headers(req.get("headers", {}), name)
        max_attempts = item.get("max_attempts", 1)
        _require(_integer(max_attempts) and 1 <= max_attempts <= MAX_ATTEMPTS, f"{name}: max_attempts must be 1–10")
        script = item.get("script")
        _require(isinstance(script, list) and bool(script), f"{name}: script must be non-empty")
        steps = []
        for index, step in enumerate(script):
            loc = f"{name}: step {index + 1}"
            _require(isinstance(step, dict) and set(step) <= {"status", "error", "headers", "body", "elapsed_ms"},
                     f"{loc}: invalid step object")
            _require(("status" in step) != ("error" in step), f"{loc}: supply exactly one status or error")
            if "status" in step:
                _require(_integer(step["status"]) and 100 <= step["status"] <= 599, f"{loc}: invalid status")
            else:
                _require(step["error"] in ("timeout", "connection"), f"{loc}: unsupported transport error")
                _require(not (set(step) & {"headers", "body"}), f"{loc}: transport errors have no body or headers")
            elapsed = step.get("elapsed_ms", 0)
            _require(_integer(elapsed) and elapsed >= 0, f"{loc}: invalid elapsed_ms")
            steps.append(Step(step.get("status"), step.get("error"), _headers(step.get("headers", {}), loc),
                              step.get("body"), elapsed))
        expect = _validate_expect(item.get("expect"), name)
        backoff = _parse_backoff(item.get("retry_backoff", {}), name)
        scenarios.append(Scenario(name, Request(method, path, headers), tuple(steps), max_attempts, expect, backoff))
    return scenarios


def _matches_type(value: Any, kind: str) -> bool:
    return {
        "object": lambda: isinstance(value, dict),
        "array": lambda: isinstance(value, list),
        "string": lambda: isinstance(value, str),
        "integer": lambda: type(value) is int,
        "number": lambda: type(value) in (int, float),
        "boolean": lambda: type(value) is bool,
        "null": lambda: value is None,
    }[kind]()


def _schema_errors(value: Any, schema: dict, path: str = "$") -> list[str]:
    kind = schema["type"]
    if not _matches_type(value, kind):
        return [f"{path}: expected {kind}"]
    errors: list[str] = []
    if kind == "object":
        props = schema.get("properties", {})
        for key in schema.get("required", []):
            if key not in value:
                errors.append(f"{path}.{key}: required field missing")
        if schema.get("additionalProperties") is False:
            for key in sorted(set(value) - set(props)):
                errors.append(f"{path}.{key}: unexpected field")
        for key, child in props.items():
            if key in value:
                errors.extend(_schema_errors(value[key], child, f"{path}.{key}"))
    if kind == "array" and "items" in schema:
        for index, item in enumerate(value):
            errors.extend(_schema_errors(item, schema["items"], f"{path}[{index}]"))
    return errors


def _json_equal(left: Any, right: Any) -> bool:
    if type(left) != type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(_json_equal(left[k], right[k]) for k in left)
    if isinstance(left, list):
        return len(left) == len(right) and all(_json_equal(a, b) for a, b in zip(left, right))
    return bool(left == right)


def _check_contract(step: Step, attempts: int, elapsed_ms: int, expect: dict) -> list[str]:
    failures = []
    if "status" in expect and step.status != expect["status"]:
        actual = step.status if step.status is not None else step.error
        failures.append(f"status: expected {expect['status']}, got {actual}")
    if "error" in expect and step.error != expect["error"]:
        failures.append(f"error: expected {expect['error']}, got {step.error or 'HTTP response'}")
    if "attempts" in expect and attempts != expect["attempts"]:
        failures.append(f"attempts: expected {expect['attempts']}, got {attempts}")
    if "max_elapsed_ms" in expect and elapsed_ms > expect["max_elapsed_ms"]:
        failures.append(f"elapsed_ms: budget {expect['max_elapsed_ms']}, got {elapsed_ms}")
    for key, value in _headers(expect.get("headers", {}), "expect").items():
        if step.headers.get(key) != value:
            failures.append(f"header {key}: value missing or different")
    if "schema" in expect:
        failures.extend(_schema_errors(step.body, expect["schema"]))
    if "body_equals" in expect and not _json_equal(step.body, expect["body_equals"]):
        failures.append("body_equals: response body differs")
    return failures


def run_scenario(scenario: Scenario) -> dict[str, Any]:
    """Replay one scenario, retrying only when permitted by policy."""
    request = scenario.request  # Same frozen logical request reused on each attempt.
    keyed = bool(request.headers.get("idempotency-key", "").strip())
    can_retry = request.method in SAFE_METHODS or keyed
    trace = []
    elapsed = 0
    latest: Step | None = None
    pending_delay = 0
    failures = []
    stop_reason = "attempt_limit"
    for i in range(scenario.max_attempts):
        if i >= len(scenario.script):
            failures.append("response script exhausted before next permitted retry")
            stop_reason = "script_exhausted"
            break
        latest = scenario.script[i]
        elapsed += pending_delay + latest.elapsed_ms
        transient = latest.error is not None or latest.status in RETRYABLE_STATUS
        trace.append({"attempt": i + 1, "status": latest.status, "error": latest.error,
                      "elapsed_ms": latest.elapsed_ms, "retry_delay_ms": pending_delay, "transient": transient,
                      "idempotency_key_present": keyed})
        if not transient:
            stop_reason = "terminal_response"
            break
        if not can_retry:
            stop_reason = "unsafe_retry_blocked"
            break
        if i + 1 < scenario.max_attempts:
            pending_delay = _retry_delay(latest, scenario.retry_backoff, i)
    assert latest is not None
    failures.extend(_check_contract(latest, len(trace), elapsed, scenario.expect))
    return {"name": scenario.name, "method": request.method, "path": request.path,
            "passed": not failures, "attempts": len(trace), "retries": len(trace) - 1,
            "elapsed_ms": elapsed, "stop_reason": stop_reason, "trace": trace, "failures": failures}


def run_suite(suite: Any) -> dict[str, Any]:
    """Validate and run a suite, returning a stable, JSON-safe report."""
    results = [run_scenario(s) for s in parse_suite(suite)]
    passed = sum(row["passed"] for row in results)
    return {"version": 1, "summary": {"scenarios": len(results), "passed": passed,
                                     "failed": len(results) - passed,
                                     "total_retries": sum(row["retries"] for row in results)},
            "scenarios": results}
