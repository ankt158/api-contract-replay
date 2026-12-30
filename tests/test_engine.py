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
            run(scenario(expect={"status": 200, "schema": {"type": "integer", "minimum": 0}}))

    def test_validation_rejects_boolean_numeric_fields(self):
        with self.assertRaises(FixtureError):
            run(scenario(max_attempts=True))
        with self.assertRaises(FixtureError):
            run(scenario(script=[{"status": False}]))
        with self.assertRaises(FixtureError):
            run(scenario(script=[{"status": 200, "elapsed_ms": True}]))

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
