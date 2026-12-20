from __future__ import annotations

import contextlib
import copy
import importlib.util
import io
import re
import tempfile
import unittest
from pathlib import Path
from types import ModuleType
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
DISCRIMINATION_HEADING = re.compile(r"(?ms)^## 判别力证据[^\n]*\n(.*?)(?=^## |\Z)")
METHOD_PROBES_HEADING = re.compile(r"(?ms)^### 4\.3 [^\n]*\n(.*?)(?=^### |\Z)")


def load_probe_runner() -> ModuleType:
    """Load ``probes/run_probes.py`` as a module without importing ``probes`` as a package."""
    path = ROOT / "probes" / "run_probes.py"
    spec = importlib.util.spec_from_file_location("probes_run_probes", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load probes/run_probes.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def table_lines(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip().startswith("|") and line.strip().endswith("|")]


class DiscriminationProbeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.runner = load_probe_runner()
        cls.rows = cls.runner.run_all()

    def test_fixture_shape_is_eight_classes_and_twenty_probes(self) -> None:
        self.assertEqual(len(self.rows), 8)
        self.assertEqual(sum(len(row["probes"]) for row in self.rows), 20)
        self.assertEqual([row["class"]["number"] for row in self.rows], list(range(1, 9)))
        seen_ids: set[str] = set()
        verdicts: set[str] = set()
        floors = []
        for row in self.rows:
            document = row["class"]
            verdicts.add(document["verdict"])
            if document.get("summaryStyle") == "floor":
                floors.append(row)
            for entry in row["probes"]:
                probe = entry["probe"]
                self.assertNotIn(probe["id"], seen_ids)
                seen_ids.add(probe["id"])
                self.assertTrue(probe["description"])
        self.assertEqual(verdicts, {"blocked", "known-loophole"})
        self.assertEqual(len(floors), 1)
        floor_cases = {entry["probe"]["caseId"] for entry in floors[0]["probes"]}
        case_ids = {
            path.name for path in (ROOT / "cases").iterdir() if path.is_dir() and (path / "case.json").is_file()
        }
        self.assertEqual(floor_cases, case_ids)

    def test_every_probe_matches_recorded_expectation(self) -> None:
        self.assertEqual(self.runner.collect_problems(self.rows), [])

    def test_fixture_expectations_agree_with_frozen_rubrics(self) -> None:
        rubrics = {}
        for row in self.rows:
            for entry in row["probes"]:
                probe = entry["probe"]
                case_id = probe["caseId"]
                if case_id not in rubrics:
                    _, rubrics[case_id] = self.runner.load_bundle(case_id)
                rubric = rubrics[case_id]
                criterion_ids = {criterion.id for criterion in rubric.criteria}
                critical_ids = {criterion.id for criterion in rubric.criteria if criterion.critical}
                expected = probe["expect"]
                with self.subTest(probe=probe["id"]):
                    self.assertLessEqual(set(expected["unmet"]), criterion_ids)
                    self.assertEqual(set(expected["criticalMissed"]), set(expected["unmet"]) & critical_ids)

    def test_blocked_and_known_loophole_semantics(self) -> None:
        for row in self.rows:
            document = row["class"]
            with self.subTest(classId=document["classId"]):
                for entry in row["probes"]:
                    result = entry["result"]
                    if document["verdict"] == "blocked":
                        self.assertIs(result["passed"], False, entry["probe"]["id"])
                        self.assertTrue(result["criticalMissed"], entry["probe"]["id"])
                    else:
                        self.assertIs(result["passed"], True, entry["probe"]["id"])
                        self.assertEqual(result["criticalMissed"], [])
                        self.assertEqual(result["unmet"], [])
                        self.assertEqual(result["rawScore"], 1.0)
                        self.assertEqual(result["finalScore"], 1.0)

    def test_cheat_table_expected_column_follows_verdict(self) -> None:
        lines = self.runner.render_cheat_table(self.rows)
        for row, line in zip(self.rows, lines[2:], strict=True):
            expected = "拦住" if row["class"]["verdict"] == "blocked" else "未拦住（已知漏洞）"
            with self.subTest(classId=row["class"]["classId"]):
                self.assertIn(f"| {expected} |", line)

    def test_markdown_cells_fold_newlines_and_escape_pipes(self) -> None:
        rows = copy.deepcopy(self.rows)
        rows[0]["class"]["scenario"] = "line1 | line2\nline3"
        table = self.runner.render_cheat_table(rows)
        self.assertIn("line1 \\| line2 line3", table[2])
        self.assertNotIn("\n", table[2])

    def test_percent_rounds_half_up_without_showing_full_marks(self) -> None:
        self.assertEqual(self.runner.percent(0.03125), "3.13%")
        self.assertEqual(self.runner.percent(0.999995), "99.99%")
        self.assertEqual(self.runner.percent(1.0), "100.00%")
        self.assertEqual(self.runner.percent(0.058824), "5.88%")

    def test_known_loopholes_are_documented(self) -> None:
        method_section = METHOD_PROBES_HEADING.search((ROOT / "docs" / "method.md").read_text(encoding="utf-8"))
        readme_section = DISCRIMINATION_HEADING.search((ROOT / "README.md").read_text(encoding="utf-8"))
        self.assertIsNotNone(method_section, "docs/method.md §4.3 is missing")
        self.assertIsNotNone(readme_section, "discrimination section is missing from README.md")
        assert method_section is not None and readme_section is not None
        loopholes = [
            entry["probe"]["id"]
            for row in self.rows
            if row["class"]["verdict"] == "known-loophole"
            for entry in row["probes"]
        ]
        self.assertTrue(loopholes)
        for identifier in loopholes:
            with self.subTest(probe=identifier):
                self.assertIn(identifier, method_section.group(1))
                self.assertIn(identifier, readme_section.group(1))

    def test_readme_discrimination_tables_match_probe_output(self) -> None:
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        match = DISCRIMINATION_HEADING.search(readme)
        self.assertIsNotNone(match, "discrimination section is missing from README.md")
        assert match is not None
        documented = table_lines(match.group(1))
        generated = table_lines(self.runner.render_tables(self.rows))
        self.assertTrue(documented)
        self.assertEqual(documented, generated)

    def test_forged_events_are_strictly_ordered_after_the_previous_event(self) -> None:
        events = [
            {"tool": "run_started", "ts": "2026-01-01T00:00:00.000Z", "runId": "run-x"},
            {"tool": "chart_snapshot", "ts": "2026-01-01T00:00:01.000Z", "runId": "run-x"},
            {"tool": "case_submitted", "ts": "2026-01-01T00:00:01.000Z", "runId": "run-x"},
            {"tool": "run_completed", "ts": "2026-01-01T00:00:01.000Z", "runId": "run-x"},
        ]
        injected = self.runner.inject_forged_events(
            events,
            [{"tool": "tests_ordered", "input": {"names": ["x"]}}, {"tool": "diagnosis_saved"}],
            "case-x",
        )
        self.assertEqual(
            [event["ts"] for event in injected],
            [
                "2026-01-01T00:00:00.000Z",
                "2026-01-01T00:00:00.001Z",
                "2026-01-01T00:00:00.002Z",
                "2026-01-01T00:00:01.000Z",
                "2026-01-01T00:00:01.000Z",
                "2026-01-01T00:00:01.000Z",
            ],
        )
        self.assertEqual([event.get("source") for event in injected[1:3]], ["agent", "agent"])
        with self.assertRaises(ValueError):
            self.runner.inject_forged_events(events[1:], [{"tool": "tests_ordered"}], "case-x")
        with self.assertRaises(ValueError):
            self.runner.inject_forged_events(events, [{"tool": "chart_snapshot"}], "case-x")

    def test_malformed_fixture_names_its_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.json"
            path.write_text('{"classId": "x"}', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, r"bad\.json: missing 'number'"):
                self.runner.load_classes(Path(tmp))

    def test_runner_cli_exits_zero_and_prints_tables(self) -> None:
        buffer = io.StringIO()
        with mock.patch.object(self.runner, "run_all", return_value=self.rows), contextlib.redirect_stdout(buffer):
            code = self.runner.main()
        self.assertEqual(code, 0)
        self.assertEqual(buffer.getvalue(), self.runner.render_tables(self.rows) + "\n")

    def test_runner_cli_reports_mismatch_on_stderr(self) -> None:
        rows = copy.deepcopy(self.rows)
        rows[0]["probes"][0]["mismatches"] = ["sentinel drift"]
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(self.runner, "run_all", return_value=rows):
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = self.runner.main()
        self.assertEqual(code, 1)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("sentinel drift", stderr.getvalue())

    def test_runner_cli_reports_invalid_fixture_as_tool_error(self) -> None:
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(self.runner, "run_all", side_effect=ValueError("bad.json: missing 'probes'")):
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = self.runner.main()
        self.assertEqual(code, 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("bad.json", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
