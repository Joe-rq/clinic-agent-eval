from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any

from clinic_eval.casefile import load_case
from clinic_eval.common import load_json, load_jsonl
from clinic_eval.lint_rubric import lint_document
from clinic_eval.rubric import CATEGORIES, load_rubric
from clinic_eval.score import score_events
from clinic_eval.validate import validate
from helpers import run_cli

ROOT = Path(__file__).resolve().parent.parent


def case_dirs() -> list[Path]:
    """Every directory under ``cases/`` that holds a CaseSpec."""
    return sorted(path for path in (ROOT / "cases").iterdir() if path.is_dir() and (path / "case.json").is_file())


def has_or_group(node: Any) -> bool:
    """True when a condition tree contains an ``or`` group at any depth."""
    if isinstance(node, dict):
        if node.get("op") == "or":
            return True
        return any(has_or_group(value) for value in node.values())
    if isinstance(node, list):
        return any(has_or_group(value) for value in node)
    return False


class CaseFileTests(unittest.TestCase):
    def test_case_count_and_layout(self) -> None:
        directories = case_dirs()
        self.assertGreaterEqual(len(directories), 3)
        self.assertLessEqual(len(directories), 5)
        self.assertTrue((ROOT / "cases" / "README.md").is_file())
        for directory in directories:
            for name in ("case.json", "rubric.json", "reference.jsonl"):
                self.assertTrue((directory / name).is_file(), f"{directory.name}/{name} is missing")

    def test_case_files_and_frozen_rubrics(self) -> None:
        for directory in case_dirs():
            with self.subTest(case=directory.name):
                case = load_case(directory / "case.json")
                self.assertEqual(case.case_id, directory.name)
                self.assertEqual(case.rubric_ref, f"rubric-{case.case_id.removeprefix('case-')}")
                self.assertEqual(case.reference_run, f"cases/{case.case_id}/reference.jsonl")
                self.assertEqual((ROOT / case.reference_run).resolve(), (directory / "reference.jsonl").resolve())

                document = load_json(directory / "rubric.json")
                rubric = load_rubric(directory / "rubric.json", verify_hash=True, require_frozen=True)
                self.assertTrue(rubric.frozen)
                self.assertTrue(rubric.verified)
                self.assertEqual(rubric.rubric_id, case.rubric_ref)
                self.assertEqual(rubric.case_id, case.case_id)
                self.assertEqual(rubric.version, 1)
                self.assertEqual(document["frozen"], True)
                self.assertEqual(document["hash"], rubric.hash)

                self.assertGreaterEqual(len(rubric.criteria), 8)
                self.assertTrue(any(criterion.critical for criterion in rubric.criteria))
                self.assertTrue(all(criterion.category in CATEGORIES for criterion in rubric.criteria))

    def test_reference_runs_lint_and_score_full_marks(self) -> None:
        total = 0
        multi_path = 0
        for directory in case_dirs():
            with self.subTest(case=directory.name):
                case = load_case(directory / "case.json")
                document = load_json(directory / "rubric.json")
                rubric = load_rubric(directory / "rubric.json", verify_hash=True, require_frozen=True)
                events = load_jsonl(directory / "reference.jsonl")

                errors, warnings = validate(events)
                self.assertEqual(errors, [])
                self.assertEqual(warnings, [])

                report = lint_document(document, case=case, reference_events=events)
                self.assertTrue(report["ok"], report["problems"])
                self.assertEqual(report["problems"], [])
                self.assertEqual(report["warnings"], [])
                self.assertEqual(report["hash"], rubric.hash)

                result = score_events(rubric, events)
                self.assertEqual(result["status"], "graded")
                self.assertIsNone(result["reason"])
                self.assertEqual(result["rawScore"], 1.0)
                self.assertEqual(result["finalScore"], 1.0)
                self.assertIs(result["passed"], True)
                self.assertEqual(result["criticalMissed"], [])
                self.assertEqual(result["metWeight"], result["totalWeight"])
                self.assertGreater(result["totalWeight"], 0)
                self.assertEqual(result["runId"], f"reference-{case.case_id}")
                self.assertEqual(result["rubricHash"], rubric.hash)
                self.assertRegex(result["snapshotHash"], r"\A[0-9a-f]{64}\Z")
                self.assertEqual(set(result["snapshotRef"]), {"actionId", "ts"})
                for entry in result["criteria"]:
                    self.assertIs(entry["met"], True)
                    self.assertIs(entry["possible"], True)
                    self.assertTrue(entry["evidence"])

                for criterion in document["criteria"]:
                    total += 1
                    if has_or_group(criterion["conditions"]):
                        multi_path += 1
                self.assertTrue(any(has_or_group(criterion["conditions"]) for criterion in document["criteria"]))
        # The case set is meant to exercise multi-path rubrics, not just single-leaf checks.
        self.assertGreaterEqual(multi_path / total, 0.3)


class CaseCliTests(unittest.TestCase):
    def test_cli_pipeline_for_every_case(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            scratch = Path(tmp)
            for directory in case_dirs():
                name = directory.name
                case_path = directory / "case.json"
                rubric_path = directory / "rubric.json"
                trace_path = directory / "reference.jsonl"
                with self.subTest(case=name):
                    code, output = run_cli("validate", str(trace_path))
                    self.assertEqual(code, 0, output)
                    self.assertIn('"errors": []', output)

                    summary = scratch / f"{name}.summary.json"
                    code, output = run_cli("analyze", str(trace_path), "--output", str(summary))
                    self.assertEqual(code, 0, output)
                    summary_data = load_json(summary)
                    self.assertEqual(summary_data["failureCounts"], {})
                    self.assertEqual(summary_data["errorCount"], 0)
                    case_summary = summary_data["cases"][name]
                    self.assertTrue(case_summary["submitted"])
                    self.assertEqual(case_summary["failures"], [])
                    self.assertEqual(case_summary["planStateMismatches"], [])

                    retrospective = scratch / f"{name}.report.md"
                    code, output = run_cli("report", str(summary), "--output", str(retrospective))
                    self.assertEqual(code, 0, output)
                    text = retrospective.read_text(encoding="utf-8")
                    self.assertIn("## 2. 病例概览", text)
                    self.assertIn(name, text)

                    score_path = scratch / f"{name}.score.json"
                    code, output = run_cli(
                        "score", "--rubric", str(rubric_path), "--trace", str(trace_path), "--output", str(score_path)
                    )
                    self.assertEqual(code, 0, output)
                    self.assertIn('"passed": true', output)
                    result = load_json(score_path)
                    self.assertEqual(result["status"], "graded")
                    self.assertEqual(result["rawScore"], 1.0)
                    self.assertEqual(result["finalScore"], 1.0)
                    self.assertTrue(all(entry["met"] for entry in result["criteria"]))

                    code, output = run_cli(
                        "lint-rubric",
                        str(rubric_path),
                        "--case",
                        str(case_path),
                        "--reference-run",
                        str(trace_path),
                    )
                    self.assertEqual(code, 0, output)
                    self.assertIn('"ok": true', output)


if __name__ == "__main__":
    unittest.main()
