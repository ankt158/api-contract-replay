import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from api_contract_replay.cli import main


class CliTests(unittest.TestCase):
    def invoke(self, args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = main(args)
        return rc, out.getvalue(), err.getvalue()

    def test_pass_and_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "report.json"
            sample = Path(__file__).parents[1] / "examples/suite.json"
            rc, out, _ = self.invoke([str(sample), "--json", str(file)])
            self.assertEqual(rc, 0)
            self.assertIn("5/5 passed", out)
            self.assertEqual(json.loads(file.read_text())["summary"]["failed"], 0)

    def test_extended_policy_demo_through_entrypoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "report.json"
            sample = Path(__file__).parents[1] / "examples/retry_policy.json"
            rc, out, _ = self.invoke([str(sample), "--json", str(target)])
            self.assertEqual(rc, 0)
            self.assertIn("1/1 passed; 2 retries", out)
            row = json.loads(target.read_text())["scenarios"][0]
            self.assertEqual(row["elapsed_ms"], 775)
            self.assertEqual([a["retry_delay_ms"] for a in row["trace"]], [0, 600, 100])

    def test_regression_returns_one(self):
        sample = Path(__file__).parents[1] / "examples/regression.json"
        rc, out, _ = self.invoke([str(sample)])
        self.assertEqual(rc, 1)
        self.assertIn("$.stock: expected integer", out)

    def test_bad_json_and_duplicate_keys_return_two(self):
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "suite.json"
            for invalid in ('{oops', '{"version":1,"version":1}', '{"version":NaN}'):
                file.write_text(invalid)
                rc, _, err = self.invoke([str(file)])
                self.assertEqual(rc, 2)
                self.assertIn("Input/report error", err)

    def test_overflow_number_and_overdeep_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "suite.json"
            for value in ('1e9999', '[' * 90 + '0' + ']' * 90):
                file.write_text('{"version":1,"scenarios":[{"name":"unsafe","request":{"method":"GET","path":"/"},'
                                '"expect":{"status":200},"script":[{"status":200,"body":' + value + '}]}]}')
                rc, _, err = self.invoke([str(file)])
                self.assertEqual(rc, 2)
                self.assertIn("Input/report error", err)

    def test_input_byte_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "suite.json"
            file.write_text(" " * 25 + "{}")
            with patch("api_contract_replay.cli.MAX_FIXTURE_BYTES", 20):
                rc, _, err = self.invoke([str(file)])
            self.assertEqual(rc, 2)
            self.assertIn("suite exceeds 20 bytes", err)

    def test_report_hardlink_cannot_replace_input_alias(self):
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "suite.json"
            file.write_text("{}")
            alias = Path(tmp) / "alias.json"
            os.link(file, alias)
            rc, _, err = self.invoke([str(file), "--json", str(alias)])
            self.assertEqual(rc, 2)
            self.assertIn("aliases", err)
            self.assertEqual(file.read_text(), "{}")
            self.assertTrue(file.samefile(alias))

    def test_report_symlink_cannot_replace_unrelated_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            unrelated = Path(tmp) / "unrelated.json"
            unrelated.write_text("unrelated")
            alias = Path(tmp) / "alias.json"
            alias.symlink_to(unrelated)
            sample = Path(__file__).parents[1] / "examples/suite.json"
            rc, _, err = self.invoke([str(sample), "--json", str(alias)])
            self.assertEqual(rc, 2)
            self.assertIn("symbolic link", err)
            self.assertEqual(unrelated.read_text(), "unrelated")
            self.assertTrue(alias.is_symlink())

    def test_existing_report_survives_failed_replace(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = Path(tmp) / "report.json"
            report.write_text("previous report")
            sample = Path(__file__).parents[1] / "examples/suite.json"
            with patch("api_contract_replay.cli.os.replace", side_effect=OSError("simulated failure")):
                rc, _, err = self.invoke([str(sample), "--json", str(report)])
            self.assertEqual(rc, 2)
            self.assertIn("simulated failure", err)
            self.assertEqual(report.read_text(), "previous report")
            self.assertEqual(list(Path(tmp).iterdir()), [report])

    def test_successful_atomic_replace(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = Path(tmp) / "report.json"
            report.write_text("old")
            sample = Path(__file__).parents[1] / "examples/suite.json"
            rc, _, _ = self.invoke([str(sample), "--json", str(report)])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(report.read_text())["summary"]["passed"], 5)
            self.assertEqual(list(Path(tmp).iterdir()), [report])

    def test_reject_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "suite.json"
            file.write_text("{}")
            rc, _, err = self.invoke([str(file), "--json", str(file)])
            self.assertEqual(rc, 2)
            self.assertIn("overwrite", err)
            self.assertEqual(file.read_text(), "{}")


if __name__ == "__main__":
    unittest.main()
