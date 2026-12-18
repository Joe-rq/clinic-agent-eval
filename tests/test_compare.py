from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from clinic_eval.analyze import summarize
from clinic_eval.common import dump_json
from clinic_eval.compare import compare_documents
from clinic_eval.rubric import parse_rubric
from clinic_eval.score import score_events
from helpers import (
    complete,
    criterion,
    envelope,
    freeze_rubric,
    group,
    leaf,
    run_cli,
    ts,
)


def frozen(*criteria: dict, **overrides: object) -> object:
    document = {
        "rubricId": "rubric-demo",
        "caseId": "case-1",
        "version": 1,
        "criteria": list(criteria) if criteria else [criterion()],
    }
    document.update(overrides)
    return parse_rubric(freeze_rubric(document))


def trace(snapshot: dict) -> list[dict]:
    return [
        envelope("chart_snapshot", action="snap-1", output=snapshot),
        envelope("case_submitted", action="sub-1", output={"timeBudgetExhausted": False, "remainingSeconds": 50}),
    ]


def summary_trace(case: str = "case-1", *extra: dict) -> list[dict]:
    events = [
        envelope("run_started", case_id=None, action="run-0", input={"caseIds": [case]}),
        envelope(
            "question_asked", case_id=case, action="q-1", input={"question": "哪里不舒服？"}, output={"reply": "咳嗽"}
        ),
        *extra,
        envelope("chart_snapshot", case_id=case, action="snap-1", output=complete()),
        envelope(
            "case_submitted",
            case_id=case,
            action="sub-1",
            output={"timeBudgetExhausted": False, "remainingSeconds": 50},
        ),
    ]
    return events


class ScoreCompareTests(unittest.TestCase):
    def setUp(self) -> None:
        rubric = frozen(
            criterion("c1", conditions=leaf("field_contains", "history", text="咳嗽")),
            criterion("c2", conditions=leaf("field_contains", "allergy", text="否认")),
            criterion(
                "c3",
                clinicalImpact=3,
                taskCentrality=0,
                category="safety",
                conditions=leaf("field_contains", "history", text="咳嗽"),
            ),
        )
        self.rubric = rubric
        self.baseline = score_events(rubric, trace(complete(history="咳嗽两天", allergy="不记得")))
        self.current = score_events(rubric, trace(complete(history="咳嗽两天")))

    def test_same_rubric_compares_with_deltas(self) -> None:
        self.assertEqual(self.baseline["rawScore"], 0.714286)
        self.assertFalse(self.baseline["passed"])
        self.assertEqual(self.current["rawScore"], 1.0)
        self.assertTrue(self.current["passed"])
        kind, markdown, comparable, warnings = compare_documents(self.baseline, self.current)
        self.assertEqual(kind, "score")
        self.assertTrue(comparable)
        self.assertEqual(warnings, [])
        self.assertIn("# 评分对比", markdown)
        self.assertIn("rawScore", markdown)
        self.assertIn("+0.2857", markdown)
        self.assertIn("改善", markdown)
        self.assertIn("c3", markdown)
        reverse_kind, reverse, _, reverse_warnings = compare_documents(self.current, self.baseline)
        self.assertEqual(reverse_kind, "score")
        self.assertEqual(reverse_warnings, [])
        self.assertIn("-0.2857", reverse)
        self.assertIn("退化", reverse)

    def test_ungraded_result_compares_without_crashing(self) -> None:
        ungraded = score_events(self.rubric, [])
        kind, markdown, comparable, warnings = compare_documents(ungraded, self.current)
        self.assertEqual(kind, "score")
        self.assertTrue(comparable)
        self.assertIn("ungraded", markdown)
        self.assertIn("missing_snapshot", markdown)
        self.assertIn("—", markdown)

    def test_rubric_hash_mismatch_warns_and_is_not_comparable(self) -> None:
        changed = frozen(
            criterion("c1", conditions=leaf("field_contains", "history", text="咳嗽")),
            criterion("c2", conditions=leaf("field_contains", "allergy", text="否认")),
            version=2,
        )
        other = score_events(changed, trace(complete(history="咳嗽两天")))
        kind, markdown, comparable, warnings = compare_documents(self.baseline, other)
        self.assertEqual(kind, "score")
        self.assertFalse(comparable)
        self.assertTrue(any("rubric hash" in text for text in warnings))
        self.assertIn("## 警告", markdown)
        self.assertIn("c3", markdown)

    def test_critical_missed_changes_are_escaped(self) -> None:
        identifier = "x|y\n## NEW"
        rubric = frozen(
            criterion(
                identifier,
                clinicalImpact=3,
                taskCentrality=0,
                category="safety",
                conditions=leaf("field_equals", "allergy", value="key"),
            )
        )
        baseline = score_events(rubric, trace(complete(allergy="key")))
        current = score_events(rubric, trace(complete()))
        self.assertTrue(baseline["passed"])
        self.assertFalse(current["passed"])
        kind, markdown, comparable, warnings = compare_documents(baseline, current)
        self.assertEqual(kind, "score")
        self.assertTrue(comparable)
        self.assertEqual(warnings, [])
        self.assertNotIn("\n## NEW", markdown)
        self.assertIn("x\\|y<br>## NEW", markdown)

    def test_case_mismatch_warns(self) -> None:
        other_rubric = frozen(caseId="case-2")
        other = score_events(
            other_rubric,
            [
                envelope("chart_snapshot", case_id="case-2", action="snap-1", output=complete()),
                envelope(
                    "case_submitted",
                    case_id="case-2",
                    action="sub-1",
                    output={"timeBudgetExhausted": False, "remainingSeconds": 50},
                ),
            ],
        )
        kind, markdown, comparable, warnings = compare_documents(other, self.current)
        self.assertEqual(kind, "score")
        self.assertFalse(comparable)
        self.assertTrue(any("病例不同" in text for text in warnings))

    def test_same_hash_contradictions_are_rejected(self) -> None:
        for key, value in (("rubricVersion", 2), ("rubricId", "other"), ("caseId", "other-case")):
            broken = json.loads(json.dumps(self.current))
            broken[key] = value
            with self.assertRaises(ValueError, msg=key):
                compare_documents(self.baseline, broken)
        broken = json.loads(json.dumps(self.current))
        broken["criteria"][0]["title"] = "改过的标题"
        with self.assertRaises(ValueError):
            compare_documents(self.baseline, broken)
        broken = json.loads(json.dumps(self.current))
        broken["criteria"][0]["id"] = "renamed"
        with self.assertRaises(ValueError):
            compare_documents(self.baseline, broken)

    def test_markdown_emphasis_and_backticks_are_escaped(self) -> None:
        rubric = frozen(
            criterion(
                "c1",
                title="**bold** ~~gone~~ `code` _em_",
                conditions=leaf("field_equals", "allergy", value="key"),
            )
        )
        baseline = score_events(rubric, trace(complete(allergy="key")))
        current = score_events(rubric, trace(complete()))
        kind, markdown, comparable, warnings = compare_documents(baseline, current)
        self.assertEqual(kind, "score")
        self.assertTrue(comparable)
        self.assertNotIn("**bold**", markdown)
        self.assertNotIn("~~gone~~", markdown)
        self.assertIn("\\*\\*bold\\*\\*", markdown)
        self.assertIn("\\~\\~gone\\~\\~", markdown)
        self.assertIn("\\`code\\`", markdown)
        self.assertIn("\\_em\\_", markdown)

    def test_inconsistent_score_result_is_rejected(self) -> None:
        broken = json.loads(json.dumps(self.current))
        broken["rawScore"] = 0.0
        broken["passed"] = False
        broken["criticalMissed"] = ["ghost"]
        with self.assertRaises(ValueError):
            compare_documents(broken, self.current)

    def test_malformed_or_mixed_documents_raise(self) -> None:
        broken = json.loads(json.dumps(self.current))
        broken["status"] = "weird"
        with self.assertRaises(ValueError):
            compare_documents(broken, self.current)
        summary = summarize(summary_trace())
        with self.assertRaises(ValueError):
            compare_documents(summary, self.current)
        with self.assertRaises(ValueError):
            compare_documents([], self.current)
        with self.assertRaises(ValueError):
            compare_documents({}, self.current)


class SummaryCompareTests(unittest.TestCase):
    def setUp(self) -> None:
        self.baseline = summarize(summary_trace())
        extra_question = envelope(
            "question_asked", action="q-2", input={"question": "还有别的不舒服吗？"}, output={"reply": "没有"}
        )
        failure = envelope("error", action="e-1", status="failed", errorCode="SOMETHING", failureId="E02", ts=ts(1))
        self.current = summarize(summary_trace("case-1", extra_question, failure))

    def test_summary_delta_table(self) -> None:
        kind, markdown, comparable, warnings = compare_documents(self.baseline, self.current)
        self.assertEqual(kind, "summary")
        self.assertTrue(comparable)
        self.assertEqual(warnings, [])
        self.assertIn("# 运行摘要对比", markdown)
        self.assertIn("| 事件总数 | 4 | 6 | +2 |", markdown)
        self.assertIn("| 失败事件数 | 0 | 1 | +1 |", markdown)
        self.assertIn("E02 submit_state_unknown", markdown)
        self.assertIn("| 问诊数 |", markdown)
        self.assertIn("| 1 | 2 | +1 |", markdown)
        self.assertIn("计划不一致数", markdown)

    def test_case_set_mismatch_warns(self) -> None:
        other = summarize(summary_trace("case-2"))
        kind, markdown, comparable, warnings = compare_documents(self.baseline, other)
        self.assertEqual(kind, "summary")
        self.assertFalse(comparable)
        self.assertTrue(any("病例集合不同" in text for text in warnings))
        self.assertIn("## 警告", markdown)
        self.assertIn("case-2", markdown)

    def test_malformed_summary_raises(self) -> None:
        broken = json.loads(json.dumps(self.baseline))
        broken["caseCount"] = 99
        with self.assertRaises(ValueError):
            compare_documents(self.baseline, broken)
        with self.assertRaises(ValueError):
            compare_documents({"eventCount": 1}, self.baseline)

    def test_impossible_schema_completeness_is_rejected(self) -> None:
        good = self.baseline
        mutations = [
            {**good, "schemaCompleteness": {"completeEvents": 4}},
            {**good, "schemaCompleteness": {"completeEvents": 5, "completeness": 1.0, "zeroDurationRate": 0.0}},
            {**good, "schemaCompleteness": {"completeEvents": 4, "completeness": 0.5, "zeroDurationRate": 0.0}},
            {**good, "schemaCompleteness": {"completeEvents": -1, "completeness": 1.0, "zeroDurationRate": 0.0}},
        ]
        for broken in mutations:
            with self.assertRaises(ValueError, msg=broken):
                compare_documents(good, broken)
        empty = summarize([])
        with self.assertRaises(ValueError):
            compare_documents(
                empty,
                {
                    **empty,
                    "schemaCompleteness": {"completeEvents": 0, "completeness": 0.0, "zeroDurationRate": 0.0},
                },
            )
        compare_documents(empty, empty)
        impossible_zero = {
            **good,
            "schemaCompleteness": {**good["schemaCompleteness"], "zeroDurationRate": 0.125},
        }
        with self.assertRaises(ValueError):
            compare_documents(good, impossible_zero)
        impossible_questions = json.loads(json.dumps(good))
        case = impossible_questions["cases"]["case-1"]
        case["questionCount"] = 33
        with self.assertRaises(ValueError):
            compare_documents(good, impossible_questions)
        impossible_tests = json.loads(json.dumps(good))
        case = impossible_tests["cases"]["case-1"]
        case["testsOrdered"] = 0
        case["testsResulted"] = 100
        with self.assertRaises(ValueError):
            compare_documents(good, impossible_tests)


class CompareCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.rubric = frozen(
            criterion("c1", conditions=leaf("field_contains", "history", text="咳嗽")),
            criterion("c2", conditions=leaf("field_contains", "allergy", text="否认")),
        )
        self.baseline = score_events(self.rubric, trace(complete(history="咳嗽两天", allergy="不记得")))
        self.current = score_events(self.rubric, trace(complete(history="咳嗽两天")))
        self.base_path = self.root / "base.json"
        self.cur_path = self.root / "cur.json"
        dump_json(self.base_path, self.baseline)
        dump_json(self.cur_path, self.current)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_compare_writes_output(self) -> None:
        output = self.root / "delta.md"
        code, printed = run_cli("compare", str(self.base_path), str(self.cur_path), "--output", str(output))
        self.assertEqual(code, 0, printed)
        summary = json.loads(printed)
        self.assertEqual(summary["output"], "[PATH]")
        self.assertEqual(summary["kind"], "score")
        self.assertTrue(summary["comparable"])
        self.assertEqual(summary["warnings"], 0)
        text = output.read_text(encoding="utf-8")
        self.assertIn("# 评分对比", text)
        self.assertIn("+0.5", text)

    def test_compare_prints_markdown_without_output(self) -> None:
        code, printed = run_cli("compare", str(self.base_path), str(self.cur_path))
        self.assertEqual(code, 0, printed)
        self.assertIn("# 评分对比", printed)
        self.assertIn("0.5", printed)
        self.assertFalse(printed.lstrip().startswith("{"))

    def test_compare_output_must_differ(self) -> None:
        code, output = run_cli("compare", str(self.base_path), str(self.cur_path), "--output", str(self.base_path))
        self.assertEqual(code, 2)
        self.assertIn("--output must differ", output)

    def test_compare_tool_errors(self) -> None:
        mixed = self.root / "summary.json"
        dump_json(mixed, summarize(summary_trace()))
        code, output = run_cli("compare", str(self.base_path), str(mixed))
        self.assertEqual(code, 2)
        self.assertIn("cannot compare", output)
        broken = self.root / "broken.json"
        dump_json(broken, {"scoreVersion": 1})
        code, output = run_cli("compare", str(self.base_path), str(broken))
        self.assertEqual(code, 2)
        code, output = run_cli("compare", str(self.root / "missing.json"), str(self.cur_path))
        self.assertEqual(code, 2)


class R3CompareValidationTests(unittest.TestCase):
    def test_evidence_shape_contradictions_are_rejected(self) -> None:
        action_rubric = frozen(criterion("c1", conditions=leaf("action_exists", "tests_ordered")))
        ordered = envelope(
            "tests_ordered",
            action="o-1",
            input={"names": ["test-alpha"]},
            output={"accepted": [{"index": 0, "name": "test-alpha"}], "rejected": []},
        )
        result = score_events(action_rubric, [ordered, *trace(complete())])
        self.assertTrue(result["criteria"][0]["met"])
        contradictory = json.loads(json.dumps(result))
        contradictory["criteria"][0]["evidence"][0]["count"] = 0
        with self.assertRaisesRegex(ValueError, "count contradicts"):
            compare_documents(result, contradictory)

        judge_rubric = frozen(criterion("c1", conditions=leaf("llm_judge", "history", prompt="判断是否记录咳嗽")))
        undecided = score_events(judge_rubric, trace(complete()))
        self.assertEqual(undecided["reason"], "judge_unavailable")
        self.assertEqual(undecided["criteria"][0]["evidence"][0]["errorCode"], "judge_disabled")
        forced = json.loads(json.dumps(undecided))
        forced["criteria"][0]["possible"] = False
        with self.assertRaises(ValueError):
            compare_documents(undecided, forced)
        empty_evidence = json.loads(json.dumps(undecided))
        empty_evidence["criteria"][0]["evidence"] = []
        with self.assertRaisesRegex(ValueError, "undetermined criterion needs unknown evidence"):
            compare_documents(undecided, empty_evidence)

    def test_same_hash_results_cannot_disagree_on_first_evidence(self) -> None:
        rubric = frozen(
            criterion("c1", conditions=leaf("field_contains", "history", text="咳嗽")),
            criterion("c2", conditions=leaf("field_contains", "allergy", text="否认")),
        )
        result = score_events(rubric, trace(complete(history="咳嗽两天")))
        altered = json.loads(json.dumps(result))
        altered["criteria"][0]["evidence"][0]["target"] = "allergy"
        with self.assertRaisesRegex(ValueError, "first evaluated condition"):
            compare_documents(result, altered)
        altered_kind = json.loads(json.dumps(result))
        altered_kind["criteria"][0]["evidence"][0] = {
            "kind": "field_regex",
            "target": "history",
            "met": True,
            "match": "咳嗽",
        }
        with self.assertRaisesRegex(ValueError, "first evaluated condition"):
            compare_documents(result, altered_kind)

    def test_summary_metadata_is_plain_text(self) -> None:
        baseline = summarize(summary_trace(), metadata={"agent": "agent-`one`", "mode": "tools"})
        current = summarize(summary_trace(), metadata={"agent": "agent-`one`", "mode": "tools"})
        _, markdown, _, _ = compare_documents(baseline, current)
        self.assertIn("- 基线：agent agent-\\`one\\` · 模式 tools · ", markdown)
        self.assertNotIn("`agent-", markdown)

    def test_summary_question_and_chart_statistics_are_checked(self) -> None:
        good = summarize(summary_trace())

        bad_attempts = json.loads(json.dumps(good))
        case = bad_attempts["cases"]["case-1"]
        case["questionCount"] = case["questionAttemptCount"] = 5
        case["questions"] = [None] * 5
        with self.assertRaisesRegex(ValueError, "questionAttemptCount exceeds eventCount"):
            compare_documents(good, bad_attempts)

        bad_question = json.loads(json.dumps(good))
        bad_question["cases"]["case-1"]["questions"] = [None]
        with self.assertRaisesRegex(ValueError, "invalid record shape"):
            compare_documents(good, bad_question)

        bad_tests = json.loads(json.dumps(good))
        case = bad_tests["cases"]["case-1"]
        case["testsOrdered"] = case["testsResulted"] = 42
        with self.assertRaisesRegex(ValueError, "test counts do not match finalState"):
            compare_documents(good, bad_tests)

        for key, value, message in (
            ("diagnosis", ["dx-other"], "diagnosis does not match"),
            ("prescriptionCount", 1, "prescriptionCount does not match"),
            ("treatmentCount", 1, "treatmentCount does not match"),
            ("instructionsLength", 5, "instructionsLength does not match"),
        ):
            broken = json.loads(json.dumps(good))
            broken["cases"]["case-1"][key] = value
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, message):
                compare_documents(good, broken)

        no_snapshot = summarize([envelope("chart_read", action="a-1")])
        compare_documents(no_snapshot, no_snapshot)
        broken_none = json.loads(json.dumps(no_snapshot))
        broken_none["cases"]["case-1"]["testsOrdered"] = 1
        with self.assertRaisesRegex(ValueError, "without a snapshot"):
            compare_documents(no_snapshot, broken_none)


class R4CompareTests(unittest.TestCase):
    def test_short_circuit_contradicting_result_is_rejected(self) -> None:
        rubric = frozen(
            criterion(
                "c1",
                conditions=group(
                    "and",
                    leaf("field_equals", "allergy", value="否认药物过敏史"),
                    leaf("field_contains", "allergy", text="已核对"),
                ),
            )
        )
        result = score_events(rubric, trace(complete()))
        self.assertFalse(result["criteria"][0]["met"])
        self.assertEqual([item["met"] for item in result["criteria"][0]["evidence"]], [True, False])
        forged = json.loads(json.dumps(result))
        forged["criteria"][0]["met"] = True
        forged["criteria"][0]["possible"] = True
        forged["metWeight"] = result["totalWeight"]
        forged["rawScore"] = 1.0
        forged["finalScore"] = 1.0
        forged["passed"] = True
        with self.assertRaisesRegex(ValueError, "last evaluated evidence item contradicts met"):
            compare_documents(result, forged)

    def test_summary_event_minimum_and_nonempty_final_state(self) -> None:
        good = summarize(summary_trace())
        too_few = json.loads(json.dumps(good))
        too_few["cases"]["case-1"]["eventCount"] = 1
        with self.assertRaisesRegex(ValueError, "eventCount is too small"):
            compare_documents(good, too_few)
        empty_state = json.loads(json.dumps(good))
        empty_state["cases"]["case-1"]["finalState"] = {}
        with self.assertRaisesRegex(ValueError, "finalState must not be empty"):
            compare_documents(good, empty_state)

    def test_analyze_summary_with_null_question_input_is_comparable(self) -> None:
        events = [
            *summary_trace(),
            envelope(
                "question_asked",
                action="q-2",
                status="failed",
                errorCode="INVALID_INPUT",
                input={"question": None},
                output={"reply": ""},
            ),
        ]
        summary = summarize(events)
        question = summary["cases"]["case-1"]["questions"][1]
        self.assertEqual(question["question"], "")
        kind, _, comparable, _ = compare_documents(summary, summary)
        self.assertEqual((kind, comparable), ("summary", True))
        self.assertIn(question["ts"], (None, question["ts"]))
        self.assertIsInstance(question["ts"], str)


class R4CompareCliTests(unittest.TestCase):
    def test_output_swapped_to_symlink_during_render_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = root / "base.json"
            cur = root / "cur.json"
            out = root / "delta.md"
            dump_json(base, summarize(summary_trace()))
            dump_json(cur, summarize(summary_trace()))
            original = compare_documents
            original_bytes = base.read_bytes()

            def swap(baseline: object, current: object) -> tuple[str, str, bool, list[str]]:
                result = original(baseline, current)
                os.symlink(base, out)
                return result

            with mock.patch("clinic_eval.compare.compare_documents", side_effect=swap):
                code, printed = run_cli("compare", str(base), str(cur), "--output", str(out))
            self.assertEqual(code, 2, printed)
            self.assertEqual(base.read_bytes(), original_bytes)
            self.assertTrue(out.is_symlink())


if __name__ == "__main__":
    unittest.main()
