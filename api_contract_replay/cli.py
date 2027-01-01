"""Command-line entry point."""
from __future__ import annotations

import argparse
import json
import os
from math import isfinite
import sys
import tempfile
from pathlib import Path

from .engine import FixtureError, run_suite

MAX_FIXTURE_BYTES = 10 * 1024 * 1024


def _reject_constant(value: str):
    raise FixtureError(f"invalid JSON constant: {value}")


def _parse_float(value: str) -> float:
    number = float(value)
    if not isfinite(number):
        raise FixtureError("non-finite JSON number")
    return number


def _read_fixture(path: Path):
    with path.open("rb") as stream:
        data = stream.read(MAX_FIXTURE_BYTES + 1)
    if len(data) > MAX_FIXTURE_BYTES:
        raise FixtureError(f"suite exceeds {MAX_FIXTURE_BYTES} bytes")
    try:
        return json.loads(data.decode("utf-8"), parse_constant=_reject_constant,
                          parse_float=_parse_float, object_pairs_hook=_no_duplicate_keys)
    except (json.JSONDecodeError, FixtureError):
        raise
    except ValueError as exc:
        raise FixtureError("invalid JSON number") from exc


def _no_duplicate_keys(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise FixtureError("duplicate JSON object key")
        value[key] = item
    return value


def _check_report_path(source: Path, target: Path) -> None:
    if source.resolve() == target.resolve() or (target.exists() and source.samefile(target)):
        raise FixtureError("report path must not overwrite input suite (including aliases)")
    if target.is_symlink():
        raise FixtureError("report path must not be a symbolic link")


def _write_report(source: Path, target: Path, report: dict) -> None:
    """Serialize first and atomically replace the report, preserving an old file on failure."""
    payload = json.dumps(report, indent=2, allow_nan=False) + "\n"
    _check_report_path(source, target)
    temp_name = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=target.parent,
                                         prefix=".api-contract-replay-", suffix=".tmp", delete=False) as temp:
            temp_name = temp.name
            temp.write(payload)
            temp.flush()
            os.fsync(temp.fileno())
        _check_report_path(source, target)
        os.replace(temp_name, target)
        temp_name = None
    finally:
        if temp_name is not None:
            Path(temp_name).unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Replay synthetic HTTP API contracts offline")
    parser.add_argument("suite", type=Path, help="version 1 JSON scenario fixture")
    parser.add_argument("--json", type=Path, metavar="FILE", help="write structured report")
    args = parser.parse_args(argv)
    try:
        if args.json:
            _check_report_path(args.suite, args.json)
        suite = _read_fixture(args.suite)
        report = run_suite(suite)
        if args.json:
            _write_report(args.suite, args.json, report)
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
