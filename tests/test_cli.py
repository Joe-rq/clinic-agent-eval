from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from clinic_eval.common import load_jsonl, write_jsonl
from helpers import run_cli, valid_trace


class CliTests(unittest.TestCase):
    def test_pipeline_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            trace = Path(tmp) / "trace.jsonl"
            write_jsonl(trace, valid_trace())

            code, output = run_cli("validate", str(trace))
            self.assertEqual(code, 0)
            self.assertIn('"errors": []', output)

            summary = Path(tmp) / "summary.json"
            code, _ = run_cli("analyze", str(trace), "--output", str(summary))
            self.assertEqual(code, 0)
            self.assertTrue(summary.is_file())

            report = Path(tmp) / "report.md"
            code, _ = run_cli("report", str(summary), "--output", str(report))
            self.assertEqual(code, 0)
            self.assertIn("## 2. 病例概览", report.read_text(encoding="utf-8"))

            redacted = Path(tmp) / "redacted.jsonl"
            code, _ = run_cli("redact", str(trace), "--output", str(redacted))
            self.assertEqual(code, 0)
            self.assertEqual(len(load_jsonl(redacted)), len(valid_trace()))

            self.assertEqual(run_cli("leak-scan", tmp)[0], 0)

    def test_validate_exit_code_is_one_on_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            trace = Path(tmp) / "trace.jsonl"
            write_jsonl(trace, [{"tool": "chart_read"}])
            self.assertEqual(run_cli("validate", str(trace))[0], 1)

    def test_analyze_defaults_to_summary_next_to_trace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            trace = Path(tmp) / "trace.jsonl"
            write_jsonl(trace, valid_trace())
            code, output = run_cli("analyze", str(trace))
            self.assertEqual(code, 0)
            self.assertIn("summary.json", output)
            self.assertTrue((Path(tmp) / "trace.summary.json").is_file())

    def test_command_help_is_forwarded(self) -> None:
        with self.assertRaises(SystemExit) as raised:
            run_cli("validate", "--help")
        self.assertEqual(raised.exception.code, 0)

    def test_version_and_unknown_command(self) -> None:
        with self.assertRaises(SystemExit) as raised:
            run_cli("--version")
        self.assertEqual(raised.exception.code, 0)
        with self.assertRaises(SystemExit) as raised:
            run_cli("no-such-command")
        self.assertEqual(raised.exception.code, 2)


class CliErrorTests(unittest.TestCase):
    """A tool failure must be told apart from a finding: exit 2 with a JSON error."""

    def test_unreadable_input(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            broken = Path(tmp) / "broken.jsonl"
            broken.write_text('{"a": 1}\n{"a": \n', encoding="utf-8")
            code, output = run_cli("validate", str(broken))
            self.assertEqual((code, '"error": "ValueError: line 2: invalid JSON' in output), (2, True))
            code, output = run_cli("validate", str(Path(tmp) / "missing.jsonl"))
            self.assertEqual((code, "FileNotFoundError" in output), (2, True))

    def test_output_must_differ_from_the_input(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            trace = Path(tmp) / "trace.jsonl"
            write_jsonl(trace, valid_trace())
            original = trace.read_bytes()
            code, output = run_cli("analyze", str(trace), "--output", str(trace))
            self.assertEqual((code, "--output must differ" in output), (2, True))
            self.assertEqual(trace.read_bytes(), original)
            summary = Path(tmp) / "summary.json"
            write_jsonl(summary, [])
            code, output = run_cli("report", str(summary), "--output", str(summary))
            self.assertEqual((code, "--output must differ" in output), (2, True))

    def test_output_must_differ_from_metadata_and_baseline_too(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            trace = Path(tmp) / "trace.jsonl"
            write_jsonl(trace, valid_trace())
            metadata = Path(tmp) / "run.json"
            metadata.write_text('{"agent": "demo"}', encoding="utf-8")
            code, output = run_cli("analyze", str(trace), "--metadata", str(metadata), "--output", str(metadata))
            self.assertEqual((code, "--output must differ" in output), (2, True))
            self.assertEqual(metadata.read_text(encoding="utf-8"), '{"agent": "demo"}')
            summary = Path(tmp) / "summary.json"
            code, _ = run_cli("analyze", str(trace), "--output", str(summary))
            self.assertEqual(code, 0)
            code, output = run_cli("report", str(summary), "--baseline", str(summary), "--output", str(summary))
            self.assertEqual((code, "--output must differ" in output), (2, True))

    def test_a_null_baseline_is_a_tool_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            trace = Path(tmp) / "trace.jsonl"
            write_jsonl(trace, valid_trace())
            summary = Path(tmp) / "summary.json"
            run_cli("analyze", str(trace), "--output", str(summary))
            baseline = Path(tmp) / "baseline.json"
            baseline.write_text("null", encoding="utf-8")
            report = Path(tmp) / "report.md"
            code, output = run_cli("report", str(summary), "--baseline", str(baseline), "--output", str(report))
            self.assertEqual((code, "ValueError" in output), (2, True))
            self.assertFalse(report.exists())

    def test_a_malformed_baseline_is_a_tool_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            trace = Path(tmp) / "trace.jsonl"
            write_jsonl(trace, valid_trace())
            summary = Path(tmp) / "summary.json"
            run_cli("analyze", str(trace), "--output", str(summary))
            baseline = Path(tmp) / "baseline.json"
            baseline.write_text('{"cases": []}', encoding="utf-8")
            report = Path(tmp) / "report.md"
            code, output = run_cli("report", str(summary), "--baseline", str(baseline), "--output", str(report))
            self.assertEqual((code, "ValueError" in output), (2, True))
            self.assertFalse(report.exists())


if __name__ == "__main__":
    unittest.main()
