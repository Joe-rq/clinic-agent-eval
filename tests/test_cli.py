from __future__ import annotations

import contextlib
import io
import tempfile
import unittest
from pathlib import Path

from helpers import valid_trace

from clinic_eval.cli import main
from clinic_eval.common import load_jsonl, write_jsonl


class CliTests(unittest.TestCase):
    def run_cli(self, *arguments: str) -> tuple[int, str]:
        buffer, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(errors):
            code = main(list(arguments))
        return code, buffer.getvalue() + errors.getvalue()

    def test_pipeline_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            trace = Path(tmp) / "trace.jsonl"
            write_jsonl(trace, valid_trace())

            code, output = self.run_cli("validate", str(trace))
            self.assertEqual(code, 0)
            self.assertIn('"errors": []', output)

            summary = Path(tmp) / "summary.json"
            code, _ = self.run_cli("analyze", str(trace), "--output", str(summary))
            self.assertEqual(code, 0)
            self.assertTrue(summary.is_file())

            report = Path(tmp) / "report.md"
            code, _ = self.run_cli("report", str(summary), "--output", str(report))
            self.assertEqual(code, 0)
            self.assertIn("## 2. 病例概览", report.read_text(encoding="utf-8"))

            redacted = Path(tmp) / "redacted.jsonl"
            code, _ = self.run_cli("redact", str(trace), "--output", str(redacted))
            self.assertEqual(code, 0)
            self.assertEqual(len(load_jsonl(redacted)), len(valid_trace()))

            code, _ = self.run_cli("leak-scan", tmp)
            self.assertEqual(code, 0)

    def test_validate_exit_code_is_one_on_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            trace = Path(tmp) / "trace.jsonl"
            write_jsonl(trace, [{"tool": "chart_read"}])
            code, _ = self.run_cli("validate", str(trace))
        self.assertEqual(code, 1)

    def test_analyze_defaults_to_summary_next_to_trace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            trace = Path(tmp) / "trace.jsonl"
            write_jsonl(trace, valid_trace())
            code, output = self.run_cli("analyze", str(trace))
            self.assertEqual(code, 0)
            self.assertIn("summary.json", output)
            self.assertTrue((Path(tmp) / "trace.summary.json").is_file())

    def test_command_help_is_forwarded(self) -> None:
        with self.assertRaises(SystemExit) as raised:
            self.run_cli("validate", "--help")
        self.assertEqual(raised.exception.code, 0)

    def test_version_and_unknown_command(self) -> None:
        with self.assertRaises(SystemExit) as raised:
            self.run_cli("--version")
        self.assertEqual(raised.exception.code, 0)
        with self.assertRaises(SystemExit) as raised:
            self.run_cli("no-such-command")
        self.assertEqual(raised.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
