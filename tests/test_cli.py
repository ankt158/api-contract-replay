import contextlib
import io
import json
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
