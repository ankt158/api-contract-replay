"""Command-line entry point."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .engine import FixtureError, run_suite


def _reject_constant(value: str):
    raise FixtureError(f"invalid JSON constant: {value}")


def _no_duplicate_keys(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise FixtureError("duplicate JSON object key")
        value[key] = item
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Replay synthetic HTTP API contracts offline")
    parser.add_argument("suite", type=Path, help="version 1 JSON scenario fixture")
    parser.add_argument("--json", type=Path, metavar="FILE", help="write structured report")
    args = parser.parse_args(argv)
    try:
        if args.json and args.json.resolve() == args.suite.resolve():
            raise FixtureError("report path must not overwrite input suite")
        suite = json.loads(args.suite.read_text(encoding="utf-8"),
                           parse_constant=_reject_constant, object_pairs_hook=_no_duplicate_keys)
        report = run_suite(suite)
        if args.json:
            args.json.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    except (OSError, UnicodeError, json.JSONDecodeError, FixtureError, RecursionError) as exc:
        print(f"Input/report error: {exc}", file=sys.stderr)
        return 2
    for row in report["scenarios"]:
        label = "PASS" if row["passed"] else "FAIL"
        print(f"{label} {row['name']} | {row['attempts']} attempt(s), {row['elapsed_ms']}ms | {row['stop_reason']}")
        for failure in row["failures"]:
            print(f"  - {failure}")
    summary = report["summary"]
    print(f"{summary['passed']}/{summary['scenarios']} passed; {summary['total_retries']} retries")
    return 1 if summary["failed"] else 0
