from __future__ import annotations

import contextlib
import importlib.util
import io
import re
import unittest
from pathlib import Path
from types import ModuleType
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
DISCRIMINATION_HEADING = re.compile(r"(?ms)^## 判别力证据[^\n]*\n(.*?)(?=^## |\Z)")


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

    def test_fixture_shape_is_six_to_eight_classes(self) -> None:
        self.assertGreaterEqual(len(self.rows), 6)
        self.assertLessEqual(len(self.rows), 8)
        seen_ids: set[str] = set()
        verdicts: set[str] = set()
        floor_classes = 0
        for row in self.rows:
            document = row["class"]
            verdicts.add(document["verdict"])
            if document.get("summaryStyle") == "floor":
                floor_classes += 1
            self.assertTrue(row["probes"], document["classId"])
            for entry in row["probes"]:
                probe = entry["probe"]
                self.assertNotIn(probe["id"], seen_ids)
                seen_ids.add(probe["id"])
                self.assertTrue(probe["description"])
        self.assertEqual(verdicts, {"blocked", "known-loophole"})
        self.assertEqual(floor_classes, 1)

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

    def test_known_loopholes_are_documented(self) -> None:
        method = (ROOT / "docs" / "method.md").read_text(encoding="utf-8")
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        loopholes = [
            entry["probe"]["id"]
            for row in self.rows
            if row["class"]["verdict"] == "known-loophole"
            for entry in row["probes"]
        ]
        self.assertTrue(loopholes)
        for identifier in loopholes:
            with self.subTest(probe=identifier):
                self.assertIn(identifier, method)
                self.assertIn(identifier, readme)

    def test_readme_discrimination_tables_match_probe_output(self) -> None:
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        match = DISCRIMINATION_HEADING.search(readme)
        self.assertIsNotNone(match, "discrimination section is missing from README.md")
        assert match is not None
        documented = table_lines(match.group(1))
        generated = table_lines(self.runner.render_tables(self.rows))
        self.assertTrue(documented)
        self.assertEqual(documented, generated)

    def test_runner_cli_exits_zero_and_prints_tables(self) -> None:
        buffer = io.StringIO()
        with mock.patch.object(self.runner, "run_all", return_value=self.rows), contextlib.redirect_stdout(buffer):
            code = self.runner.main()
        self.assertEqual(code, 0)
        output = buffer.getvalue()
        self.assertIn("| 病例 | rawScore | finalScore | passed | criticalMissed |", output)
        self.assertIn("| # | 类别 | 场景 | 预期 | 实测 | 拦住？ |", output)


if __name__ == "__main__":
    unittest.main()
