from copy import deepcopy
import json
from pathlib import Path
import unittest

from api_contract_replay import FixtureError, run_suite


def scenario(**overrides):
    item = {
        "name": "test",
        "request": {"method": "GET", "path": "/test"},
        "script": [{"status": 200, "body": {"count": 1}, "elapsed_ms": 15}],
        "expect": {"status": 200},
    }
    item.update(overrides)
    return item


def run(item):
    return run_suite({"version": 1, "scenarios": [item]})["scenarios"][0]


class EngineTests(unittest.TestCase):
    def test_demo_passes_deterministically(self):
        suite = json.loads((Path(__file__).parents[1] / "examples/suite.json").read_text())
        before = deepcopy(suite)
        result = run_suite(suite)
        self.assertEqual(result["summary"], {"scenarios": 5, "passed": 5, "failed": 0, "total_retries": 3})
        self.assertEqual(result, run_suite(suite))
        self.assertEqual(suite, before)

    def test_retry_recovers(self):
        result = run(scenario(max_attempts=3,
                              script=[{"error": "connection", "elapsed_ms": 12},
                                      {"status": 503, "elapsed_ms": 10},
                                      {"status": 200, "elapsed_ms": 5}],
                              expect={"status": 200, "attempts": 3, "max_elapsed_ms": 27}))
        self.assertTrue(result["passed"])
        self.assertEqual(result["elapsed_ms"], 27)
        self.assertEqual(result["stop_reason"], "terminal_response")

    def test_backoff_exponential_and_capped(self):
        r = run(scenario(max_attempts=4, retry_backoff={"base_delay_ms": 20, "max_delay_ms": 50},
                         script=[{"status": 503, "elapsed_ms": 10}] * 3 + [{"status": 200, "elapsed_ms": 5}],
                         expect={"status": 200, "attempts": 4, "max_elapsed_ms": 145}))
        self.assertTrue(r["passed"])
        self.assertEqual([x["retry_delay_ms"] for x in r["trace"]], [0, 20, 40, 50])
        self.assertEqual(r["elapsed_ms"], 145)

    def test_retry_after_capped_and_included_in_budget(self):
        r = run(scenario(max_attempts=3, retry_backoff={"respect_retry_after": True, "max_delay_ms": 800},
                         script=[{"status": 429, "headers": {"Retry-After": "5"}},
                                 {"status": 503, "headers": {"Retry-After": "0"}},
                                 {"status": 200}],
                         expect={"status": 200, "max_elapsed_ms": 799}))
        self.assertFalse(r["passed"])
        self.assertEqual([x["retry_delay_ms"] for x in r["trace"]], [0, 800, 0])

    def test_retry_after_ignores_invalid_or_unrelated_hints(self):
        for first in [
            {"status": 503, "headers": {"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"}},
            {"status": 500, "headers": {"Retry-After": "3"}},
            {"status": 429, "headers": {"Retry-After": "-1"}},
        ]:
            with self.subTest(first=first):
                r = run(scenario(max_attempts=2, retry_backoff={"respect_retry_after": True, "base_delay_ms": 10},
                                 script=[first, {"status": 200}]))
                self.assertEqual(r["elapsed_ms"], 10)

    def test_no_delay_for_unsafe_or_final_attempt(self):
        for kwargs in [{"request": {"method": "POST", "path": "/"}}, {"max_attempts": 1}]:
            item = scenario(max_attempts=2, retry_backoff={"base_delay_ms": 50},
                            script=[{"status": 503, "elapsed_ms": 3}, {"status": 200}],
                            expect={"status": 503})
            item.update(kwargs)
            self.assertEqual(run(item)["elapsed_ms"], 3)

    def test_invalid_backoff_rejected(self):
        for config in [[], {"base_delay_ms": True}, {"base_delay_ms": 3, "max_delay_ms": 2},
                       {"max_delay_ms": 600_001}, {"respect_retry_after": "yes"}, {"jitter": True}]:
            with self.subTest(config=config), self.assertRaises(FixtureError):
                run(scenario(retry_backoff=config))

    def test_unkeyed_post_does_not_retry(self):
        result = run(scenario(request={"method": "POST", "path": "/test"},
                              script=[{"status": 503}, {"status": 201}],
                              max_attempts=2, expect={"status": 503, "attempts": 1}))
        self.assertTrue(result["passed"])
        self.assertEqual(result["stop_reason"], "unsafe_retry_blocked")

    def test_blank_key_does_not_enable_retries(self):
        result = run(scenario(request={"method": "PATCH", "path": "/test", "headers": {"Idempotency-Key": "  "}},
                              script=[{"error": "timeout"}, {"status": 200}],
                              max_attempts=2, expect={"error": "timeout", "attempts": 1}))
        self.assertTrue(result["passed"])
        self.assertFalse(result["trace"][0]["idempotency_key_present"])

    def test_keyed_post_recovers_without_exposing_key(self):
        result = run(scenario(request={"method": "POST", "path": "/test", "headers": {"IDEMPOTENCY-KEY": "secret-placeholder"}},
                              script=[{"error": "timeout"}, {"status": 201}],
                              max_attempts=2, expect={"status": 201, "attempts": 2}))
        self.assertTrue(result["passed"])
        self.assertTrue(all(t["idempotency_key_present"] for t in result["trace"]))
        self.assertNotIn("secret-placeholder", json.dumps(result))

    def test_client_error_never_retries_even_with_key(self):
        result = run(scenario(request={"method": "POST", "path": "/test", "headers": {"Idempotency-Key": "key"}},
                              script=[{"status": 400}, {"status": 201}],
                              max_attempts=3, expect={"status": 400, "attempts": 1}))
        self.assertTrue(result["passed"])
        self.assertEqual(result["stop_reason"], "terminal_response")

    def test_attempt_cap(self):
        result = run(scenario(script=[{"status": 503}, {"status": 503}, {"status": 200}],
                              max_attempts=2, expect={"status": 503, "attempts": 2}))
        self.assertTrue(result["passed"])
        self.assertEqual(result["stop_reason"], "attempt_limit")

    def test_exhausted_script_is_failure(self):
        result = run(scenario(script=[{"status": 503}], max_attempts=2, expect={"status": 503}))
        self.assertFalse(result["passed"])
        self.assertEqual(result["stop_reason"], "script_exhausted")

    def test_trace_assertion_catches_changed_intermediate_outcome(self):
        r = run(scenario(max_attempts=2, script=[{"error": "connection", "elapsed_ms": 8}, {"status": 200}],
                         expect={"status": 200, "attempt_trace": [{"error": "timeout"}, {"status": 200}]}))
        self.assertFalse(r["passed"])
        self.assertEqual(r["failures"], ["attempt_trace[1].error: expected timeout, got connection"])

    def test_trace_assertions_waits_latency_and_reason(self):
        item = scenario(max_attempts=2, retry_backoff={"base_delay_ms": 10},
                        script=[{"status": 503, "elapsed_ms": 3}, {"status": 200, "elapsed_ms": 4}],
                        expect={"status": 200, "stop_reason": "terminal_response", "attempt_trace":
                                [{"status": 503, "max_elapsed_ms": 3, "retry_delay_ms": 0},
                                 {"status": 200, "max_elapsed_ms": 4, "retry_delay_ms": 10}]})
        self.assertTrue(run(item)["passed"])
        item["expect"]["attempt_trace"][1]["max_elapsed_ms"] = 3
        item["expect"]["attempt_trace"][1]["retry_delay_ms"] = 9
        item["expect"]["stop_reason"] = "attempt_limit"
        self.assertEqual(len(run(item)["failures"]), 3)

    def test_trace_length_and_stop_reason(self):
        r = run(scenario(expect={"status": 200, "stop_reason": "unsafe_retry_blocked",
                                 "attempt_trace": [{"status": 200}, {"status": 200}]}))
        self.assertIn("attempt_trace: expected 2 records, got 1", r["failures"])
        self.assertIn("stop_reason: expected unsafe_retry_blocked, got terminal_response", r["failures"])

    def test_bad_trace_expectations(self):
        for config in [{"stop_reason": []}, {"stop_reason": "other"}, {"attempt_trace": []},
                       {"attempt_trace": [{}]}, {"attempt_trace": [{"status": 200, "error": "timeout"}]},
                       {"attempt_trace": [{"status": True}]}, {"attempt_trace": [{"error": "other"}]},
                       {"attempt_trace": [{"status": 200, "retry_delay_ms": -1}]},
                       {"attempts": 2, "attempt_trace": [{"status": 200}]}]:
            with self.subTest(config=config), self.assertRaises(FixtureError):
                run(scenario(expect={"status": 200, **config}))

    def test_case_insensitive_header_names(self):
        result = run(scenario(script=[{"status": 200, "headers": {"Content-Type": "application/json"}}],
                              expect={"status": 200, "headers": {"CONTENT-TYPE": "application/json"}}))
        self.assertTrue(result["passed"])

    def test_schema_nested_failures(self):
        result = run(scenario(script=[{"status": 200, "body": {"items": [{"id": True}, {}], "extra": "x"}}],
                              expect={"status": 200, "schema": {
                                  "type": "object", "additionalProperties": False,
                                  "properties": {"items": {"type": "array", "items": {
                                      "type": "object", "required": ["id"],
                                      "properties": {"id": {"type": "integer"}}}}},
                                  "required": ["items"]}}))
        self.assertFalse(result["passed"])
        self.assertEqual(result["failures"], ["$.extra: unexpected field", "$.items[0].id: expected integer",
                                               "$.items[1].id: required field missing"])

    def test_schema_bounds_and_enum_nested(self):
        schema = {"type": "object", "properties": {
            "stock": {"type": "integer", "minimum": 0, "maximum": 99},
            "state": {"type": "string", "enum": ["ready", "pending"], "minLength": 3},
            "tags": {"type": "array", "minItems": 1, "maxItems": 2,
                     "items": {"type": "string", "maxLength": 3}},
        }}
        valid = {"stock": 99, "state": "ready", "tags": ["a", "xyz"]}
        item = scenario(script=[{"status": 200, "body": valid}], expect={"status": 200, "schema": schema})
        self.assertTrue(run(item)["passed"])
        item["script"][0]["body"] = {"stock": -1, "state": "x", "tags": ["long", "a", "b"]}
        self.assertEqual(run(item)["failures"], [
            "$.stock: below minimum", "$.state: not in enum", "$.state: below minLength",
            "$.tags: above maxItems", "$.tags[0]: above maxLength"])

    def test_enum_is_exact_and_type_sensitive(self):
        r = run(scenario(script=[{"status": 200, "body": 1.0}],
                         expect={"status": 200, "schema": {"type": "number", "enum": [1]}}))
        self.assertEqual(r["failures"], ["$: not in enum"])

    def test_invalid_value_constraints_rejected(self):
        for schema in [{"type": "string", "minimum": 1},
                       {"type": "integer", "minimum": True}, {"type": "number", "maximum": float("inf")},
                       {"type": "integer", "minimum": 3, "maximum": 2},
                       {"type": "array", "minItems": -1}, {"type": "array", "maxItems": 1.5},
                       {"type": "string", "minLength": 2, "maxLength": 1},
                       {"type": "number", "enum": []}, {"type": "integer", "enum": [1, 1]}]:
            with self.subTest(schema=schema), self.assertRaises(FixtureError):
                run(scenario(expect={"status": 200, "schema": schema}))

    def test_inclusive_boundary_checks(self):
        cases = [({"type": "number", "minimum": 1.5, "maximum": 1.5}, 1.5),
                 ({"type": "string", "minLength": 1, "maxLength": 1}, "é"),
                 ({"type": "array", "minItems": 0, "maxItems": 0}, [])]
        for schema, body in cases:
            with self.subTest(schema=schema):
                r = run(scenario(script=[{"status": 200, "body": body}],
                                 expect={"status": 200, "schema": schema}))
                self.assertTrue(r["passed"])

    def test_body_equals_is_type_sensitive(self):
        result = run(scenario(script=[{"status": 200, "body": {"x": True}}],
                              expect={"status": 200, "body_equals": {"x": 1}}))
        self.assertFalse(result["passed"])

    def test_budget_exceeded(self):
        result = run(scenario(expect={"status": 200, "max_elapsed_ms": 14}))
        self.assertFalse(result["passed"])
        self.assertIn("budget", result["failures"][0])

    def test_errors_and_status_are_mutually_exclusive(self):
        with self.assertRaises(FixtureError):
            run(scenario(script=[{"status": 200, "error": "timeout"}]))
        with self.assertRaises(FixtureError):
            run(scenario(expect={"status": 200, "error": "timeout"}))

    def test_validation_rejects_unknown_schema_keyword(self):
        with self.assertRaises(FixtureError):
            run(scenario(expect={"status": 200, "schema": {"type": "integer", "exclusiveMinimum": 0}}))

    def test_validation_rejects_boolean_numeric_fields(self):
        with self.assertRaises(FixtureError):
            run(scenario(max_attempts=True))
        with self.assertRaises(FixtureError):
            run(scenario(script=[{"status": False}]))
        with self.assertRaises(FixtureError):
            run(scenario(script=[{"status": 200, "elapsed_ms": True}]))

    def test_direct_library_rejects_non_json_values(self):
        for value in (float("nan"), float("inf"), float("-inf"), {1: "one"}, (1, 2), object()):
            with self.subTest(kind=type(value)), self.assertRaises(FixtureError):
                run(scenario(script=[{"status": 200, "body": value}]))

    def test_direct_library_rejects_deep_or_cyclic_fixtures(self):
        deep = []
        for _ in range(90):
            deep = [deep]
        cyclic = []
        cyclic.append(cyclic)
        for value in (deep, cyclic):
            with self.assertRaisesRegex(FixtureError, "nesting depth"):
                run(scenario(script=[{"status": 200, "body": value}]))

    def test_direct_library_rejects_wide_fixture(self):
        with self.assertRaisesRegex(FixtureError, "JSON values"):
            run(scenario(script=[{"status": 200, "body": [0] * 100_001}]))

    def test_duplicate_names_rejected(self):
        with self.assertRaises(FixtureError):
            run_suite({"version": 1, "scenarios": [scenario(), scenario()]})

    def test_duplicate_header_names_rejected(self):
        with self.assertRaises(FixtureError):
            run(scenario(request={"method": "GET", "path": "/", "headers": {"X-Id": "a", "x-id": "b"}}))

    def test_reject_absolute_and_scheme_relative_paths(self):
        for path in ("https://example.test", "//example.test"):
            with self.subTest(path=path), self.assertRaises(FixtureError):
                run(scenario(request={"method": "GET", "path": path}))


if __name__ == "__main__":
    unittest.main()
