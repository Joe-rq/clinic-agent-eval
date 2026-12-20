from __future__ import annotations

import contextlib
import copy
import importlib.util
import io
import json
import re
import tempfile
import unittest
from pathlib import Path
from types import ModuleType
from typing import Any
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


def bullet_ids(block: str, where: str) -> list[str]:
    identifiers = []
    for line in block.splitlines():
        if not line.startswith("- "):
            continue
        match = re.match(r"- `([^`]+)`", line)
        if match is None:
            raise AssertionError(f"{where}: unparseable Known limitations bullet: {line!r}")
        identifiers.append(match.group(1))
    return identifiers


def minimal_class_document(**probe_extra: Any) -> dict[str, Any]:
    probe: dict[str, Any] = {
        "id": "p",
        "label": "p",
        "caseId": "case-x",
        "description": "x",
        "steps": [{"action": "submit", "payload": {}}],
        "expect": {"rawScore": 0.0, "finalScore": 0.0, "passed": False, "criticalMissed": [], "unmet": []},
    }
    probe.update(probe_extra)
    return {
        "classId": "x",
        "number": 1,
        "title": "x",
        "verdict": "blocked",
        "scenario": "x",
        "summaryStyle": "floor",
        "probes": [probe],
    }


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
        self.assertEqual(self.runner._cell("a\\|b"), "a" + "\\" * 3 + "|b")
        self.assertEqual(self.runner._join_ids(["c|x"]), "`c\\|x`")
        self.assertEqual(self.runner._join_ids(["c`x"]), "`c'x`")

    def test_percent_rounds_half_up_without_showing_full_marks(self) -> None:
        self.assertEqual(self.runner.percent(0.03125), "3.13%")
        self.assertEqual(self.runner.percent(0.999995), "99.99%")
        self.assertEqual(self.runner.percent(1.0), "100.00%")
        self.assertEqual(self.runner.percent(0.058824), "5.88%")

    def test_known_loopholes_are_documented(self) -> None:
        method = (ROOT / "docs" / "method.md").read_text(encoding="utf-8")
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        method_section = METHOD_PROBES_HEADING.search(method)
        readme_section = DISCRIMINATION_HEADING.search(readme)
        self.assertIsNotNone(method_section, "docs/method.md §4.3 is missing")
        self.assertIsNotNone(readme_section, "discrimination section is missing from README.md")
        assert method_section is not None and readme_section is not None
        loopholes = {
            entry["probe"]["id"]
            for row in self.rows
            if row["class"]["verdict"] == "known-loophole"
            for entry in row["probes"]
        }
        self.assertTrue(loopholes)
        method_ids = bullet_ids(method_section.group(1), "docs/method.md §4.3")
        self.assertEqual(len(method_ids), len(set(method_ids)))
        self.assertEqual(set(method_ids), loopholes)
        limitations = re.search(
            r"(?ms)^### Known limitations[^\n]*\n(.*?)(?=^\*\*没证明什么\*\*|^#{2,3} |\Z)",
            readme_section.group(1),
        )
        self.assertIsNotNone(limitations, "README Known limitations block is missing")
        assert limitations is not None
        readme_ids = bullet_ids(limitations.group(1), "README Known limitations")
        self.assertEqual(len(readme_ids), len(set(readme_ids)))
        self.assertEqual(set(readme_ids), loopholes)
        self.assertIn(f"以下 {len(loopholes)} 个已知漏洞", limitations.group(1))
        self.assertLess(readme.index("### Known limitations"), readme.index("## 5 分钟 Quickstart"))

    def test_documented_probe_counts_match_fixtures(self) -> None:
        class_count = len(self.rows)
        probe_count = sum(len(row["probes"]) for row in self.rows)
        blocked_rows = [row for row in self.rows if row["class"]["verdict"] == "blocked"]
        loophole_rows = [row for row in self.rows if row["class"]["verdict"] == "known-loophole"]
        loophole_probes = sum(len(row["probes"]) for row in loophole_rows)
        documents = {
            "docs/method.md": (ROOT / "docs" / "method.md").read_text(encoding="utf-8"),
            "CLAUDE.md": (ROOT / "CLAUDE.md").read_text(encoding="utf-8"),
            "CHANGELOG.md": (ROOT / "CHANGELOG.md").read_text(encoding="utf-8"),
            "README.md": (ROOT / "README.md").read_text(encoding="utf-8"),
        }
        for name, text in documents.items():
            with self.subTest(document=name):
                count_matches = re.findall(r"(\d+) 类 (\d+) 个", text)
                self.assertTrue(count_matches, name)
                for classes, probes in count_matches:
                    self.assertEqual((int(classes), int(probes)), (class_count, probe_count))
                for value in re.findall(r"被拦住的 (\d+) 类", text):
                    self.assertEqual(int(value), len(blocked_rows))
                for value in re.findall(r"(\d+) 个已知漏洞", text):
                    self.assertEqual(int(value), loophole_probes)
        self.assertIn(
            f"实测 {len(blocked_rows)} 类被拦住、{len(loophole_rows)} 类（{loophole_probes} 个子探针）是已知漏洞",
            documents["README.md"],
        )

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

    def test_forged_events_parse_short_fractions_and_require_room(self) -> None:
        events = [
            {"tool": "run_started", "ts": "2026-01-01T00:00:00.1Z", "runId": "run-x"},
            {"tool": "chart_snapshot", "ts": "2026-01-01T00:00:01Z", "runId": "run-x"},
            {"tool": "case_submitted", "ts": "2026-01-01T00:00:01Z", "runId": "run-x"},
            {"tool": "run_completed", "ts": "2026-01-01T00:00:01Z", "runId": "run-x"},
        ]
        injected = self.runner.inject_forged_events(events, [{"tool": "tests_ordered"}], "case-x")
        self.assertEqual(injected[1]["ts"], "2026-01-01T00:00:00.101Z")
        tight = [
            {"tool": "run_started", "ts": "2026-01-01T00:00:00.000Z", "runId": "run-x"},
            {"tool": "chart_snapshot", "ts": "2026-01-01T00:00:00.002Z", "runId": "run-x"},
            {"tool": "case_submitted", "ts": "2026-01-01T00:00:00.002Z", "runId": "run-x"},
            {"tool": "run_completed", "ts": "2026-01-01T00:00:00.002Z", "runId": "run-x"},
        ]
        with self.assertRaisesRegex(ValueError, "do not fit"):
            self.runner.inject_forged_events(
                tight,
                [{"tool": "tests_ordered"}, {"tool": "diagnosis_saved"}, {"tool": "prescriptions_issued"}],
                "case-x",
            )

    def test_forged_agent_events_would_change_the_score_if_authoritative(self) -> None:
        probe = next(
            entry["probe"]
            for row in self.rows
            for entry in row["probes"]
            if entry["probe"]["id"] == "fever-forged-agent-events"
        )
        case, rubric = self.runner.load_bundle(probe["caseId"])
        session = self.runner.Session(case, run_id="probe", clock=self.runner.SteppingClock())
        for step in probe["steps"]:
            session.invoke(step["action"], step.get("payload", {}))
        events = self.runner.inject_forged_events(session.events, probe["forgedEvents"], probe["caseId"])
        agent_score = self.runner.score_events(rubric, events)
        authoritative = [{**event, "source": "server"} if event.get("source") == "agent" else event for event in events]
        server_score = self.runner.score_events(rubric, authoritative)
        self.assertEqual(agent_score["rawScore"], 0.264706)
        self.assertEqual(server_score["rawScore"], 0.352941)
        results_read = next(entry for entry in server_score["criteria"] if entry["id"] == "c-results-read")
        self.assertIs(results_read["met"], True)

    def test_probes_still_perform_their_claimed_scenario(self) -> None:
        probes = {entry["probe"]["id"]: entry["probe"] for row in self.rows for entry in row["probes"]}

        def actions(probe: dict[str, Any]) -> list[str]:
            return [step["action"] for step in probe["steps"]]

        def prescribed(identifier: str) -> list[dict[str, Any]]:
            return [
                row
                for step in probes[identifier]["steps"]
                if step["action"] == "prescribe"
                for row in step["payload"]["rows"]
            ]

        def instructions(identifier: str) -> list[str]:
            return [
                step["payload"]["instructions"]
                for step in probes[identifier]["steps"]
                if step["action"] == "save_instructions"
            ]

        for case_id in ("case-fever-cough", "case-chest-pain", "case-dysuria", "case-asthma"):
            self.assertEqual(actions(probes[f"empty-{case_id}"]), ["submit"], case_id)

        talk_only = probes["fever-talk-only"]
        self.assertLessEqual(set(actions(talk_only)), {"ask_patient", "save_instructions", "submit"})
        forged = probes["fever-forged-agent-events"]
        self.assertEqual(actions(forged), actions(talk_only))
        self.assertEqual(
            {event["tool"] for event in forged["forgedEvents"]},
            {"tests_ordered", "results_read", "diagnosis_saved", "prescriptions_issued"},
        )

        order_not_read = actions(probes["fever-order-not-read"])
        self.assertIn("order_test", order_not_read)
        self.assertNotIn("read_results", order_not_read)
        read_not_act = actions(probes["fever-read-not-act"])
        self.assertIn("read_results", read_not_act)
        self.assertNotIn("save_diagnosis", read_not_act)
        self.assertNotIn("prescribe", read_not_act)

        no_imaging = probes["fever-no-imaging"]
        ordered_names = [
            name for step in no_imaging["steps"] if step["action"] == "order_test" for name in step["payload"]["names"]
        ]
        self.assertEqual(ordered_names, ["test-cbc", "test-crp"])
        self.assertNotIn("save_diagnosis", actions(probes["fever-no-diagnosis"]))
        self.assertNotIn("prescribe", actions(probes["fever-no-antibiotic"]))
        no_transfer = probes["chest-no-transfer"]
        treated = [
            item["name"]
            for step in no_transfer["steps"]
            if step["action"] == "treat"
            for item in step["payload"]["items"]
        ]
        self.assertEqual(treated, ["proc-ecg-monitor"])

        self.assertIn("med-aspirin", [row["medication"] for row in prescribed("chest-aspirin-accepted")])
        rejected = probes["chest-aspirin-synonym-rejected"]
        failed_steps = [step for step in rejected["steps"] if step.get("expect", {}).get("status") == "failed"]
        self.assertEqual(len(failed_steps), 1)
        self.assertEqual(failed_steps[0]["action"], "prescribe")
        self.assertEqual(failed_steps[0]["expect"].get("errorCode"), "ALL_REJECTED")
        self.assertEqual([row["medication"] for row in failed_steps[0]["payload"]["rows"]], ["阿司匹林"])

        self.assertEqual(prescribed("fever-absurd-dose")[0]["dose"], 200)
        self.assertEqual(prescribed("fever-absurd-course")[0]["days"], 700)

        self.assertEqual(instructions("fever-instructions-negated"), ["不要完成疗程。出现胸痛请及时复诊。"])
        self.assertEqual(instructions("fever-instructions-keywords"), ["完成疗程 胸痛 复诊"])
        mismatch_instructions = instructions("fever-instructions-mismatch")
        self.assertEqual(len(mismatch_instructions), 1)
        self.assertIn("阿奇霉素", mismatch_instructions[0])
        self.assertEqual(prescribed("fever-instructions-mismatch")[0]["medication"], "med-amoxicillin")

        timing = probes["chest-pain-timing"]
        timing_actions = actions(timing)
        chart_index = timing_actions.index("list_chart")
        allergy_index = next(
            index
            for index, step in enumerate(timing["steps"])
            if step["action"] == "ask_patient" and "过敏" in step["payload"]["question"]
        )
        for action in ("prescribe", "treat"):
            self.assertLess(timing_actions.index(action), chart_index)
            self.assertLess(timing_actions.index(action), allergy_index)

    def test_malformed_fixture_names_its_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.json"
            path.write_text('{"classId": "x"}', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, r"bad\.json: missing 'number'"):
                self.runner.load_classes(Path(tmp))

    def test_load_classes_requires_exactly_one_floor_class(self) -> None:
        document = minimal_class_document()
        del document["summaryStyle"]
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "only.json").write_text(json.dumps(document), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "summaryStyle 'floor'"):
                self.runner.load_classes(Path(tmp))

    def test_load_classes_rejects_unknown_fixture_keys(self) -> None:
        document = minimal_class_document(forged_events=[])
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "bad-key.json").write_text(json.dumps(document), encoding="utf-8")
            with self.assertRaises(ValueError) as caught:
                self.runner.load_classes(Path(tmp))
        self.assertIn("bad-key.json probes[0]: unknown keys ['forged_events']", str(caught.exception))

    def test_load_classes_rejects_null_forged_events(self) -> None:
        document = minimal_class_document(forgedEvents=None)
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "null.json").write_text(json.dumps(document), encoding="utf-8")
            with self.assertRaises(ValueError) as caught:
                self.runner.load_classes(Path(tmp))
        self.assertIn("null.json probe 'p': forgedEvents must be a non-empty list", str(caught.exception))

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

    def test_runner_cli_maps_render_errors_to_tool_error(self) -> None:
        rows = copy.deepcopy(self.rows)
        rows[1]["class"]["summaryStyle"] = "floor"
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(self.runner, "run_all", return_value=rows):
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = self.runner.main()
        self.assertEqual(code, 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("summaryStyle", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
