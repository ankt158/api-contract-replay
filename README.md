# API Contract Replay

An offline, deterministic contract-testing harness that exposes regressions in
HTTP response shapes, retry policy and latency budgets without relying on a live
API or flaky network. The fixtures in this repository are entirely synthetic.

## Why

Service integrations often fail in less obvious ways than a bad status code:
a stock count becomes a string, a timeout triggers duplicate writes, or repeated
recoverable errors exhaust a latency budget. Replaying these cases makes the
expected behavior explicit and gives CI a reproducible regression signal.

## Features

- Script HTTP statuses, timeout and connection errors with simulated timing.
- Retry the configured transient statuses (429, 500, 502, 503, 504) or transport
  errors, bounded by a per-scenario attempt cap.
- Optional capped exponential retry delays and Retry-After delta-seconds,
  accounted in simulated latency budgets (no real sleeping).
- Prevent automatic retries of POST or PATCH unless a nonblank idempotency key
  is supplied; retain the same logical request for each attempt.
- Assert status or transport error, number of attempts, total elapsed budget,
  case-insensitive response header names, exact typed JSON body equality, and
  nested response schemas with value boundaries and exact enums.
- Assert every attempted status/error, per-attempt latency and scheduled wait,
  plus the exact retry stop reason so successful final statuses cannot hide
  changed intermediate behavior.
- Classify terminal responses, blocked unsafe retries, exhausted attempts and
  insufficient response scripts.
- Write deterministic JSON reports atomically for CI ingestion; nonzero exit codes
  indicate failed expectations or invalid fixtures.
- No runtime third-party dependencies, external services or secrets required.

## Architecture

```text
JSON scenario fixture
  -> strict parser / schema definition validation
  -> logical request + scripted response sequence
  -> bounded retry policy (method / idempotency key / transient result)
  -> terminal outcome + attempt trace
  -> contract assertions
  -> console output + optional JSON report + process exit code
```

The simulator consumes each mock response at most once in order. A scenario
never shares state or consumes responses from another scenario. The engine
returns ordinary JSON-safe dictionaries and is usable as a library, while the
CLI handles file input/output and exit status.

## Quick start

Requires Python 3.10 or newer. From the repository root:

```bash
python -m api_contract_replay examples/suite.json --json report.json
python -m unittest discover -s tests -v
```

Optional editable install (requires setuptools):

```bash
python -m pip install -e .
api-contract-replay examples/suite.json
```

Expected demo output:

```text
PASS read recovers from 503 | 2 attempt(s), 60ms | terminal_response
PASS keyed order retries after timeout | 2 attempt(s), 120ms | terminal_response
PASS unkeyed order never blindly retries | 1 attempt(s), 100ms | unsafe_retry_blocked
PASS permanent client error is terminal | 1 attempt(s), 12ms | terminal_response
PASS rate limit exhaustion remains visible | 2 attempt(s), 18ms | attempt_limit
5/5 passed; 3 retries
```

To exercise the new retry policy, attempt assertions and bounded schema together:

```bash
python -m api_contract_replay examples/retry_policy.json --json report.json
```

The synthetic inventory read recovers after two retries; its 775 ms simulated
elapsed time contains 700 ms of capped waits and passes an 800 ms budget.

To see a purposeful regression:

```bash
python -m api_contract_replay examples/regression.json
```

This reports `$.stock: expected integer` and exits with code 1.

## Fixture format

A suite is a JSON object with integer `version: 1` and a nonempty
`scenarios` list. Each scenario must have a unique name, request, script and
expectations.

```json
{
  "version": 1,
  "scenarios": [
    {
      "name": "GET recovers",
      "request": {"method": "GET", "path": "/sample"},
      "max_attempts": 2,
      "script": [
        {"status": 503, "elapsed_ms": 10},
        {"status": 200, "elapsed_ms": 20, "body": {"value": 3}}
      ],
      "expect": {
        "status": 200,
        "attempts": 2,
        "max_elapsed_ms": 40,
        "schema": {
          "type": "object",
          "required": ["value"],
          "properties": {"value": {"type": "integer"}},
          "additionalProperties": false
        }
      }
    }
  ]
}
```

| Field | Behavior |
| --- | --- |
| `request.method` | GET, HEAD, OPTIONS, PUT, DELETE, POST or PATCH |
| `request.path` | Relative API path beginning with a single slash |
| `request.headers` | Optional string-to-string map; key names ignore case |
| `max_attempts` | 1–10, defaults to 1 |
| `retry_backoff` | Optional policy: `base_delay_ms` (default 0), `max_delay_ms` (default 600000), `respect_retry_after` (default false) |
| `script` | Nonempty mock response/transport-error records |
| `script[].status` | Integer 100–599; mutually exclusive with error |
| `script[].error` | `timeout` or `connection`; mutually exclusive with status |
| `script[].elapsed_ms` | Nonnegative integer simulated duration, defaults to 0 |
| `script[].headers/body` | Optional HTTP response headers and any JSON body |
| `expect.status/error` | Exactly one required |
| `expect.attempts` | Optional exact attempt count |
| `expect.stop_reason` | Optional exact terminal reason (see reports) |
| `expect.attempt_trace` | Optional list of 1–10 exact per-attempt outcome assertions; each requires status or error, with optional max_elapsed_ms and retry_delay_ms |
| `expect.max_elapsed_ms` | Optional inclusive elapsed-time budget |
| `expect.headers` | Optional exact expected values; header names case-insensitive |
| `expect.body_equals` | Optional exact JSON value (bool/int and int/float are distinct) |
| `expect.schema` | Optional strict schema subset described below |

When enabled, the retry wait is min(base × 2^retry_index, cap), where the
first retry has index 0. For a 429 or 503, a valid non-negative decimal
Retry-After delta-seconds may raise this wait up to the cap; other hints,
including HTTP-date, are ignored. The first attempt has no wait. Each actual
attempt reports its preceding `retry_delay_ms` and total elapsed time includes
those waits; no wait is charged for an unattempted retry.

An `attempt_trace` assertion expects an exact record count; its optional
`max_elapsed_ms` covers only the script duration for that attempt, while
`retry_delay_ms` checks the preceding wait exactly. For example,
`[{"status": 503, "retry_delay_ms": 0}, {"status": 200, "retry_delay_ms": 50}]`
protects the retry sequence as well as the final response. The overall
`max_elapsed_ms` assertion still includes all waits.

Schema keywords supported: `type`, `required`, `properties`, `items`,
`additionalProperties`, `minimum`, `maximum`, `minLength`, `maxLength`,
`minItems`, `maxItems` and `enum`. Types: object, array, string, integer, number,
boolean and null. The subset is intentionally not a complete JSON Schema
implementation; unsupported keywords are rejected instead of silently ignored.

Value constraints are inclusive. Numeric bounds apply to integer/number
schemas and exclude booleans and non-finite floats. String length uses Unicode
code points; array length uses item count. Enum matches exact typed JSON
values (e.g. 1 and 1.0 are distinct), consistent with `body_equals`.
Malformed bounds and duplicate enum entries fail fixture validation; a response
that violates a valid constraint fails the contract. Reports name the violated
constraint, not the private response or enum values.

## Report and exit codes

The report stores version, scenario totals, pass/fail count and total retries.
Each scenario reports method/path, elapsed time, attempts, retries, stopping
reason, trace and human-readable failure list. Raw header values, idempotency
keys and response bodies are not copied into the report. The CLI writes
reports using a temporary sibling and an atomic replace, so a failed write
does not truncate an existing report. It rejects report destinations that
alias the source (including hardlinks) and symbolic-link destinations.
This protects normal local use; it does not guarantee safety under concurrent
adversarial filesystem modifications.

- **0**: all contracts passed
- **1**: at least one contract failed
- **2**: input validation, file read or report write error

CI runs both normal and regression fixtures and unit tests on Python 3.10 and
3.12.

## Limitations and next steps

This is a mock replay harness, **not a live HTTP load tester**. It intentionally
opens no sockets, adds no real sleep, and does not establish actual
server-side idempotency. An idempotency key is only an explicit fixture-level
signal that a caller intends the operation to be replay-safe; an actual service
must document and implement that guarantee. PUT/DELETE retry behavior assumes
their usual idempotent semantics. HTTP-date Retry-After, jitter, circuit breaking,
authentication, streaming, and full JSON Schema/OpenAPI support are not modeled.
Timing is deterministic and simulated, not measured service latency.
Keep fixture names, paths, and schema field names synthetic: these appear in
reports. The CLI supports local trusted fixtures, not untrusted uploads. It rejects
duplicate JSON object keys, NaN/infinities (including overflowing exponents)
and input files above 10 MiB. Both the CLI and library reject non-JSON values,
nested structures deeper than 80 levels and suites over 100,000 JSON values.
These are input safeguards, not a full resource or hostile-upload sandbox.

This portfolio demonstration was built with AI assistance. It does not claim
production deployment, customer usage, or independently verified performance.
