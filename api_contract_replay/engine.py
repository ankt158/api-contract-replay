"""Scripted HTTP transport, conservative retries and contract checks.

No sockets or external HTTP libraries are used. A suite is an ordered set of
synthetic scenarios; each scenario owns a response script and request.
"""
from __future__ import annotations

from dataclasses import dataclass
from math import isfinite
from typing import Any

RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "PUT", "DELETE"})
METHODS = SAFE_METHODS | {"POST", "PATCH"}
MAX_ATTEMPTS = 10
MAX_BACKOFF_MS = 600_000
MAX_JSON_DEPTH = 80
MAX_JSON_VALUES = 100_000
STOP_REASONS = frozenset({"terminal_response", "attempt_limit", "unsafe_retry_blocked", "script_exhausted"})


class FixtureError(ValueError):
    """The input suite is malformed or uses unsupported features."""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise FixtureError(message)


def _integer(value: Any) -> bool:
    return type(value) is int


def _validate_json_tree(root: Any) -> None:
    """Share strict JSON/depth checks between direct library and CLI callers."""
    # Iterators keep the work stack proportional to depth, not array width.
    stack = [(iter((root,)), 0)]
    visited = 0
    while stack:
        siblings, depth = stack[-1]
        try:
            value = next(siblings)
        except StopIteration:
            stack.pop()
            continue
        visited += 1
        _require(visited <= MAX_JSON_VALUES, f"suite exceeds {MAX_JSON_VALUES} JSON values")
        _require(depth <= MAX_JSON_DEPTH, f"suite exceeds JSON nesting depth {MAX_JSON_DEPTH}")
        kind = type(value)
        if kind is dict:
            _require(all(type(key) is str for key in value), "JSON object keys must be strings")
            stack.append((iter(value.values()), depth + 1))
        elif kind is list:
            stack.append((iter(value), depth + 1))
        else:
            _require(value is None or kind in (str, bool, int) or (kind is float and isfinite(value)),
                     "suite contains a non-JSON or non-finite value")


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


def _finite_number(value: Any) -> bool:
    return type(value) is int or (type(value) is float and isfinite(value))


def _validate_bounds(schema: dict, kind: str, path: str) -> None:
    pairs = (
        ("minimum", "maximum", ("integer", "number"), _finite_number),
        ("minLength", "maxLength", ("string",), lambda v: _integer(v) and v >= 0),
        ("minItems", "maxItems", ("array",), lambda v: _integer(v) and v >= 0),
    )
    for lower, upper, kinds, validator in pairs:
        for key in (lower, upper):
            if key in schema:
                _require(kind in kinds, f"{path}: {key} not valid for {kind}")
                _require(validator(schema[key]), f"{path}: invalid {key}")
        if lower in schema and upper in schema:
            _require(schema[lower] <= schema[upper], f"{path}: {lower} exceeds {upper}")
    if "enum" in schema:
        values = schema["enum"]
        _require(isinstance(values, list) and bool(values), f"{path}: enum must be a non-empty array")
        for i, value in enumerate(values):
            _require(not any(_json_equal(value, other) for other in values[:i]), f"{path}: duplicate enum value")


def _schema_check(schema: Any, path: str = "schema") -> None:
    _require(isinstance(schema, dict), f"{path}: expected an object")
    allowed = {"type", "required", "properties", "items", "additionalProperties",
               "minimum", "maximum", "minLength", "maxLength", "minItems", "maxItems", "enum"}
    _require(not set(schema) - allowed, f"{path}: unsupported schema keyword")
    kind = schema.get("type")
    _require(kind in ("object", "array", "string", "integer", "number", "boolean", "null"),
             f"{path}: missing or unsupported type")
    _require(kind == "object" or not (set(schema) & {"required", "properties", "additionalProperties"}),
             f"{path}: object keywords require object type")
    _require(kind == "array" or "items" not in schema, f"{path}: items requires array type")
    _validate_bounds(schema, kind, path)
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


def _validate_trace_expect(raw: Any, name: str) -> None:
    _require(isinstance(raw, list) and 1 <= len(raw) <= MAX_ATTEMPTS,
             f"{name}: attempt_trace must contain 1–10 records")
    for index, record in enumerate(raw, 1):
        loc = f"{name}: attempt_trace[{index}]"
        _require(isinstance(record, dict) and set(record) <= {"status", "error", "max_elapsed_ms", "retry_delay_ms"},
                 f"{loc}: invalid assertion")
        _require(("status" in record) != ("error" in record), f"{loc}: assert exactly one status or error")
        if "status" in record:
            _require(_integer(record["status"]) and 100 <= record["status"] <= 599, f"{loc}: invalid status")
        else:
            _require(record["error"] in ("timeout", "connection"), f"{loc}: unsupported transport error")
        for key in ("max_elapsed_ms", "retry_delay_ms"):
            if key in record:
                _require(_integer(record[key]) and record[key] >= 0, f"{loc}: invalid {key}")


def _validate_expect(expect: Any, name: str) -> dict[str, Any]:
    _require(isinstance(expect, dict) and bool(expect), f"{name}: expect must be a non-empty object")
    allowed = {"status", "error", "attempts", "max_elapsed_ms", "headers", "schema", "body_equals", "stop_reason", "attempt_trace"}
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
    if "stop_reason" in expect:
        _require(isinstance(expect["stop_reason"], str) and expect["stop_reason"] in STOP_REASONS,
                 f"{name}: invalid stop_reason")
    if "attempt_trace" in expect:
        _validate_trace_expect(expect["attempt_trace"], name)
        if "attempts" in expect:
            _require(expect["attempts"] == len(expect["attempt_trace"]), f"{name}: attempts conflicts with attempt_trace length")
    if "headers" in expect:
        _headers(expect["headers"], name)
    if "schema" in expect:
        _schema_check(expect["schema"])
    return expect


def parse_suite(suite: Any) -> list[Scenario]:
    _validate_json_tree(suite)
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
        "number": lambda: _finite_number(value),
        "boolean": lambda: type(value) is bool,
        "null": lambda: value is None,
    }[kind]()


def _schema_errors(value: Any, schema: dict, path: str = "$") -> list[str]:
    kind = schema["type"]
    if not _matches_type(value, kind):
        return [f"{path}: expected {kind}"]
    errors: list[str] = []
    if "enum" in schema and not any(_json_equal(value, item) for item in schema["enum"]):
        errors.append(f"{path}: not in enum")
    if kind in ("integer", "number"):
        if "minimum" in schema and value < schema["minimum"]:
            errors.append(f"{path}: below minimum")
        if "maximum" in schema and value > schema["maximum"]:
            errors.append(f"{path}: above maximum")
    if kind in ("string", "array"):
        lower, upper = ("minLength", "maxLength") if kind == "string" else ("minItems", "maxItems")
        if lower in schema and len(value) < schema[lower]:
            errors.append(f"{path}: below {lower}")
        if upper in schema and len(value) > schema[upper]:
            errors.append(f"{path}: above {upper}")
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


def _check_retry_contract(trace: list[dict], reason: str, expect: dict) -> list[str]:
    failures = []
    if "stop_reason" in expect and reason != expect["stop_reason"]:
        failures.append(f"stop_reason: expected {expect['stop_reason']}, got {reason}")
    if "attempt_trace" not in expect:
        return failures
    expected_trace = expect["attempt_trace"]
    if len(trace) != len(expected_trace):
        failures.append(f"attempt_trace: expected {len(expected_trace)} records, got {len(trace)}")
    for i, (actual, desired) in enumerate(zip(trace, expected_trace), 1):
        for key in ("status", "error", "retry_delay_ms"):
            if key in desired and desired[key] != actual[key]:
                failures.append(f"attempt_trace[{i}].{key}: expected {desired[key]}, got {actual[key]}")
        if "max_elapsed_ms" in desired and actual["elapsed_ms"] > desired["max_elapsed_ms"]:
            failures.append(f"attempt_trace[{i}].elapsed_ms: budget {desired['max_elapsed_ms']}, got {actual['elapsed_ms']}")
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
    failures.extend(_check_retry_contract(trace, stop_reason, scenario.expect))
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
