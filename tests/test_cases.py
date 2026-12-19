from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from types import ModuleType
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


def rubric_stats(directory: Path) -> tuple[int, int, int]:
    """Return (criteria, critical, multi-path) counts for one case's frozen rubric."""
    rubric = load_rubric(directory / "rubric.json", verify_hash=True, require_frozen=True)
    document = load_json(directory / "rubric.json")
    multi = sum(1 for criterion in document["criteria"] if has_or_group(criterion["conditions"]))
    return len(rubric.criteria), sum(1 for criterion in rubric.criteria if criterion.critical), multi


def readme_table_stats() -> dict[str, tuple[int, int, int]]:
    """Read the case statistics table from ``cases/README.md``."""
    stats: dict[str, tuple[int, int, int]] = {}
    text = (ROOT / "cases" / "README.md").read_text(encoding="utf-8")
    for line in text.splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) != 6 or not cells[0].startswith("`case-") or not cells[0].endswith("`"):
            continue
        try:
            counts = (int(cells[3]), int(cells[4]), int(cells[5]))
        except ValueError:
            continue
        stats[cells[0].strip("`")] = counts
    return stats


def load_reference_runner() -> ModuleType:
    """Load ``cases/run_reference.py`` as a module without importing ``cases`` as a package."""
    path = ROOT / "cases" / "run_reference.py"
    spec = importlib.util.spec_from_file_location("cases_run_reference", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load cases/run_reference.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class CaseFileTests(unittest.TestCase):
    def test_case_count_and_layout(self) -> None:
        directories = case_dirs()
        self.assertGreaterEqual(len(directories), 3)
        self.assertLessEqual(len(directories), 5)
        self.assertTrue((ROOT / "cases" / "README.md").is_file())
        for directory in directories:
            for name in ("case.json", "rubric.json", "reference_steps.json", "reference.jsonl"):
                self.assertTrue((directory / name).is_file(), f"{directory.name}/{name} is missing")

    def test_case_files_and_frozen_rubrics(self) -> None:
        for directory in case_dirs():
            with self.subTest(case=directory.name):
                case = load_case(directory / "case.json")
                self.assertEqual(case.case_id, directory.name)
                self.assertEqual(case.reference_run, f"cases/{case.case_id}/reference.jsonl")
                self.assertEqual((ROOT / case.reference_run).resolve(), (directory / "reference.jsonl").resolve())

                document = load_json(directory / "rubric.json")
                rubric = load_rubric(directory / "rubric.json", verify_hash=True, require_frozen=True)
                self.assertTrue(rubric.frozen)
                self.assertTrue(rubric.verified)
                self.assertEqual(rubric.rubric_id, case.rubric_ref)
                self.assertEqual(rubric.case_id, case.case_id)
                self.assertGreaterEqual(rubric.version, 1)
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
        # The case set is meant to exercise real multi-path rubrics, not just single-leaf checks.
        self.assertGreaterEqual(multi_path / total, 0.2)

    def test_cases_readme_stats_match_rubrics(self) -> None:
        computed = {directory.name: rubric_stats(directory) for directory in case_dirs()}
        documented = readme_table_stats()
        self.assertEqual(documented, computed)
        text = (ROOT / "cases" / "README.md").read_text(encoding="utf-8")
        match = re.search(r"合计\s*(\d+)\s*条判据、\s*(\d+)\s*条 critical、\s*(\d+)\s*条含", text)
        self.assertIsNotNone(match, "total line is missing from cases/README.md")
        assert match is not None
        totals = (
            sum(stats[0] for stats in computed.values()),
            sum(stats[1] for stats in computed.values()),
            sum(stats[2] for stats in computed.values()),
        )
        self.assertEqual(tuple(int(group) for group in match.groups()), totals)


class ReferenceReplayTests(unittest.TestCase):
    def test_replayed_reference_matches_committed_trace(self) -> None:
        runner = load_reference_runner()
        with tempfile.TemporaryDirectory() as tmp:
            for directory in case_dirs():
                with self.subTest(case=directory.name):
                    output = Path(tmp) / f"{directory.name}.jsonl"
                    summary = runner.run_reference(directory, output)
                    self.assertEqual(summary["caseId"], directory.name)
                    self.assertEqual(summary["mode"], "tools")
                    self.assertEqual(summary["steps"], len(runner.load_steps(directory)))
                    fresh = load_jsonl(output)
                    committed = load_jsonl(directory / "reference.jsonl")
                    self.assertEqual(len(fresh), len(committed))
                    for index, (new, old) in enumerate(zip(fresh, committed, strict=True)):
                        new_without_timing = {key: value for key, value in new.items() if key != "durationMs"}
                        old_without_timing = {key: value for key, value in old.items() if key != "durationMs"}
                        self.assertEqual(new_without_timing, old_without_timing, f"event {index} differs")
                    errors, warnings = validate(fresh)
                    self.assertEqual(errors, [])
                    self.assertEqual(warnings, [])

    def test_reference_replay_refuses_existing_output(self) -> None:
        runner = load_reference_runner()
        with tempfile.TemporaryDirectory() as tmp:
            existing = Path(tmp) / "taken.jsonl"
            existing.write_text("", encoding="utf-8")
            with self.assertRaises(ValueError):
                runner.run_reference(case_dirs()[0], existing)
            self.assertEqual(existing.read_text(encoding="utf-8"), "")

    def test_invalid_step_arguments_are_rejected(self) -> None:
        runner = load_reference_runner()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "reference_steps.json"
            path.write_text(
                json.dumps([{"method": "ask_patient", "arguments": {"prompt": "unexpected"}}]),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                runner.load_steps(Path(tmp))

    def test_main_reports_invalid_steps_as_tool_error(self) -> None:
        runner = load_reference_runner()
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            shutil.copyfile(case_dirs()[0] / "case.json", directory / "case.json")
            (directory / "reference_steps.json").write_text(
                json.dumps([{"method": "ask_patient", "arguments": {"prompt": "unexpected"}}]),
                encoding="utf-8",
            )
            output = directory / "out.jsonl"
            stdout, stderr = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = runner.main([str(directory), "--output", str(output)])
            self.assertEqual(code, 2)
            self.assertEqual(stdout.getvalue(), "")
            self.assertIn("reference_steps.json", json.loads(stderr.getvalue())["error"])
            self.assertFalse(output.exists())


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
