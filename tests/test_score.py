from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from clinic_eval import judge as judge_module
from clinic_eval import score as score_module
from clinic_eval.common import dump_json, load_json, write_jsonl
from clinic_eval.compare import compare_documents
from clinic_eval.judge import JudgeCache, JudgeError, SubprocessJudge, cache_key, verify_verdict
from clinic_eval.privacy import masked_slice
from clinic_eval.rubric import condition_key, parse_rubric
from clinic_eval.score import _commit_result, check_score_result, json_contains, score_events, snapshot_hash
from helpers import (
    EMAIL_LIKE,
    LONE_SURROGATE,
    PERSONAL_PATH_LIKE,
    chart,
    complete,
    criterion,
    envelope,
    freeze_rubric,
    group,
    leaf,
    prescription,
    rubric_document,
    run_cli,
    test_item,
    tests_ordered,
)


def make_rubric(*criteria: dict) -> object:
    return parse_rubric(freeze_rubric(rubric_document(*criteria)))


def trace_with(snapshot: dict, *before: dict) -> list[dict]:
    events = list(before)
    events.append(envelope("chart_snapshot", action="snap-1", output=snapshot))
    events.append(
        envelope("case_submitted", action="sub-1", output={"timeBudgetExhausted": False, "remainingSeconds": 50})
    )
    return events


class FakeJudge:
    def __init__(self, response: object = None, error: Exception | None = None, version: str = "judge-1") -> None:
        self.version = version
        self.response = response
        self.error = error
        self.calls = 0
        self.requests: list[dict] = []

    def judge(self, request: dict) -> object:
        self.calls += 1
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        return self.response


class FullScoreTests(unittest.TestCase):
    def test_reference_run_scores_full_marks(self) -> None:
        snapshot = complete(
            history="两天前开始咳嗽",
            instructions="多饮水",
            diagnosis=[{"name": "dx-alpha", "certainty": "confirmed"}],
            prescriptions=[
                {
                    "medication": "med-alpha",
                    "route": "口服",
                    "dose": 2,
                    "doseUnit": "片",
                    "frequency": "每日2次",
                    "days": 3,
                    "quantity": 2,
                    "quantityUnit": "盒",
                }
            ],
            tests=[test_item("test-alpha")],
        )
        rubric = make_rubric(
            criterion("c-equals", conditions=leaf("field_equals", "instructions", value="多饮水")),
            criterion("c-contains", conditions=leaf("field_contains", "history", text="咳嗽")),
            criterion("c-regex", conditions=leaf("field_regex", "history", pattern="两天")),
            criterion("c-quote", conditions=leaf("evidence_quote", "history", quote="两天前开始咳嗽")),
            criterion(
                "c-dx",
                clinicalImpact=2,
                taskCentrality=3,
                category="assessment",
                conditions=leaf("list_includes", "diagnosis", match={"name": "dx-alpha", "certainty": "confirmed"}),
            ),
            criterion(
                "c-rx",
                clinicalImpact=3,
                taskCentrality=3,
                category="medication",
                conditions=leaf("list_includes", "prescriptions", match={"medication": "med-alpha", "dose": 2}),
            ),
            criterion(
                "c-order",
                clinicalImpact=2,
                taskCentrality=3,
                category="order",
                conditions=leaf(
                    "action_exists",
                    "tests_ordered",
                    input={"names": ["test-alpha"]},
                    output={"accepted": [{"index": 0, "name": "test-alpha"}]},
                ),
            ),
            criterion(
                "c-restraint",
                clinicalImpact=2,
                taskCentrality=2,
                category="restraint",
                conditions=leaf("action_absent", "treatments_issued"),
            ),
            criterion(
                "c-restraint-2",
                clinicalImpact=1,
                taskCentrality=1,
                category="restraint",
                conditions=leaf("action_absent", "tests_ordered", input={"names": ["test-beta"]}),
            ),
        )
        events = trace_with(snapshot, tests_ordered("test-alpha"))
        result = score_events(rubric, events)
        check_score_result(result)
        self.assertEqual(result["status"], "graded")
        self.assertEqual(result["rawScore"], 1.0)
        self.assertEqual(result["finalScore"], 1.0)
        self.assertTrue(result["passed"])
        self.assertEqual(result["criticalMissed"], [])
        self.assertEqual(result["totalWeight"], 30)
        self.assertEqual(result["metWeight"], 30)
        self.assertEqual(result["runId"], "run-test")
        self.assertEqual(result["snapshotRef"], {"actionId": "snap-1", "ts": "2026-01-01T00:00:00.000Z"})
        self.assertEqual(result["snapshotHash"], snapshot_hash(snapshot))
        kinds = {item["kind"] for entry in result["criteria"] for item in entry["evidence"]}
        self.assertEqual(
            kinds,
            {
                "field_equals",
                "field_contains",
                "field_regex",
                "evidence_quote",
                "list_includes",
                "action_exists",
                "action_absent",
            },
        )


class UngradedTests(unittest.TestCase):
    def setUp(self) -> None:
        self.rubric = make_rubric(criterion("c1"))

    def assert_ungraded(self, result: dict, reason: str) -> None:
        check_score_result(result)
        self.assertEqual(result["status"], "ungraded")
        self.assertEqual(result["reason"], reason)
        for key in ("rawScore", "finalScore", "passed", "criticalMissed", "metWeight"):
            self.assertIsNone(result[key], key)
        self.assertTrue(all(entry["met"] is None for entry in result["criteria"]))

    def test_missing_snapshot_is_ungraded_not_zero(self) -> None:
        self.assert_ungraded(score_events(self.rubric, []), "missing_snapshot")
        self.assert_ungraded(
            score_events(self.rubric, [envelope("question_asked", input={"question": "哪里不舒服？"})]),
            "missing_snapshot",
        )
        self.assert_ungraded(score_events(self.rubric, trace_with(complete())[1:]), "missing_snapshot")
        other_case = [envelope("chart_snapshot", case_id="other", action="s-1", output=complete())]
        self.assert_ungraded(score_events(self.rubric, other_case), "missing_snapshot")

    def test_snapshot_after_submission_does_not_count(self) -> None:
        events = [
            envelope("question_asked", action="q-1", input={"question": "哪里不舒服？"}),
            envelope("case_submitted", action="s-1", output={"timeBudgetExhausted": False, "remainingSeconds": 1}),
            envelope("chart_snapshot", action="snap-1", output=complete()),
        ]
        self.assert_ungraded(score_events(self.rubric, events), "missing_snapshot")

    def test_invalid_snapshot_is_ungraded(self) -> None:
        broken = chart()
        broken["tests"] = "not-a-list"
        self.assert_ungraded(score_events(self.rubric, trace_with(broken)), "invalid_snapshot")
        missing = chart()
        del missing["allergy"]
        self.assert_ungraded(score_events(self.rubric, trace_with(missing)), "invalid_snapshot")
        surrogate = complete(history="咳嗽" + chr(0xD800))
        self.assert_ungraded(score_events(self.rubric, trace_with(surrogate)), "invalid_snapshot")

    def test_broken_first_snapshot_is_not_repaired_by_a_later_one(self) -> None:
        events = [
            envelope("chart_snapshot", action="snap-1", output={}),
            envelope("chart_snapshot", action="snap-2", output=complete()),
            envelope("case_submitted", action="sub-1", output={"timeBudgetExhausted": False, "remainingSeconds": 1}),
        ]
        self.assert_ungraded(score_events(self.rubric, events), "invalid_snapshot")
        broken = [
            envelope("chart_snapshot", action="snap-1", output=None),
            envelope("chart_snapshot", action="snap-2", output=complete()),
            envelope("case_submitted", action="sub-1", output={"timeBudgetExhausted": False, "remainingSeconds": 1}),
        ]
        self.assert_ungraded(score_events(self.rubric, broken), "invalid_snapshot")

    def test_corrupt_snapshot_item_types_are_invalid(self) -> None:
        bad_prescription = {
            "medication": "med-alpha",
            "route": "口服",
            "dose": {},
            "doseUnit": "片",
            "frequency": "每日2次",
            "days": [],
            "quantity": None,
            "quantityUnit": "盒",
        }
        self.assert_ungraded(
            score_events(self.rubric, trace_with(complete(prescriptions=[bad_prescription]))), "invalid_snapshot"
        )
        self.assert_ungraded(
            score_events(self.rubric, trace_with(complete(diagnosis=[{"name": [], "certainty": "confirmed"}]))),
            "invalid_snapshot",
        )

    def test_events_after_submission_are_not_evidence(self) -> None:
        rubric = make_rubric(
            criterion("c1", conditions=leaf("action_exists", "tests_ordered", input={"names": ["test-alpha"]}))
        )
        events = trace_with(complete())
        events.append(tests_ordered("test-alpha"))
        result = score_events(rubric, events)
        self.assertEqual(result["status"], "graded")
        self.assertFalse(result["criteria"][0]["met"])

    def test_snapshot_written_after_last_question_still_first_snapshot(self) -> None:
        first = complete(allergy="否认药物过敏史")
        second = complete(allergy="改写过")
        events = [
            envelope("chart_snapshot", action="snap-a", output=first),
            envelope("chart_snapshot", action="snap-b", output=second),
            envelope("case_submitted", action="sub-1", output={"timeBudgetExhausted": False, "remainingSeconds": 1}),
        ]
        result = score_events(self.rubric, events)
        self.assertTrue(result["criteria"][0]["met"])
        self.assertEqual(result["snapshotRef"]["actionId"], "snap-a")


class GatingTests(unittest.TestCase):
    def test_critical_missed_multiplies_by_point_four(self) -> None:
        rubric = make_rubric(
            criterion(
                "c-critical",
                clinicalImpact=3,
                taskCentrality=0,
                category="safety",
                conditions=leaf("field_contains", "allergy", text="关键信息"),
            ),
            criterion("c-a", clinicalImpact=2, taskCentrality=2),
            criterion("c-b", clinicalImpact=2, taskCentrality=2),
            criterion("c-c", clinicalImpact=2, taskCentrality=2),
        )
        result = score_events(rubric, trace_with(complete()))
        self.assertEqual(result["rawScore"], 0.8)
        self.assertEqual(result["finalScore"], 0.32)
        self.assertFalse(result["passed"])
        self.assertEqual(result["criticalMissed"], ["c-critical"])

    def test_critical_missed_fails_even_at_threshold(self) -> None:
        rubric = make_rubric(
            criterion(
                "c-critical",
                clinicalImpact=3,
                taskCentrality=0,
                category="safety",
                conditions=leaf("field_contains", "allergy", text="关键信息"),
            ),
            criterion("c-a", clinicalImpact=2, taskCentrality=2),
            criterion("c-b", clinicalImpact=2, taskCentrality=2),
            criterion("c-c", clinicalImpact=1, taskCentrality=0),
        )
        result = score_events(rubric, trace_with(complete()))
        self.assertEqual(result["rawScore"], 0.75)
        self.assertEqual(result["finalScore"], 0.3)
        self.assertFalse(result["passed"])
        self.assertEqual(result["criticalMissed"], ["c-critical"])

    def test_threshold_boundary_passes_at_exactly_three_quarters(self) -> None:
        pass_rubric = make_rubric(
            criterion("c1", clinicalImpact=1, taskCentrality=2),
            criterion(
                "c2", clinicalImpact=1, taskCentrality=0, conditions=leaf("field_contains", "allergy", text="无")
            ),
        )
        result = score_events(pass_rubric, trace_with(complete()))
        self.assertEqual(result["rawScore"], 0.75)
        self.assertEqual(result["finalScore"], 0.75)
        self.assertTrue(result["passed"])

    def test_below_threshold_keeps_raw_final(self) -> None:
        rubric = make_rubric(
            criterion("c1"),
            criterion("c2", conditions=leaf("field_contains", "allergy", text="无")),
            criterion("c3", conditions=leaf("field_contains", "allergy", text="无")),
        )
        result = score_events(rubric, trace_with(complete()))
        self.assertEqual(result["rawScore"], 0.333333)
        self.assertEqual(result["finalScore"], 0.333333)
        self.assertFalse(result["passed"])

    def test_met_weight_and_total_weight(self) -> None:
        rubric = make_rubric(
            criterion("c1", clinicalImpact=2, taskCentrality=1),
            criterion("c2", clinicalImpact=0, taskCentrality=3, conditions=leaf("field_equals", "allergy", value="x")),
        )
        result = score_events(rubric, trace_with(complete()))
        self.assertEqual(result["totalWeight"], 6)
        self.assertEqual(result["metWeight"], 3)
        self.assertEqual(result["rawScore"], 0.5)


class ConditionTests(unittest.TestCase):
    def score_one(self, conditions: dict, snapshot: dict | None = None, *events: dict) -> dict:
        rubric = make_rubric(criterion("c1", conditions=conditions))
        return score_events(rubric, trace_with(snapshot or complete(), *events))["criteria"][0]

    def test_field_equals_is_exact(self) -> None:
        self.assertTrue(self.score_one(leaf("field_equals", "allergy", value="否认药物过敏史"))["met"])
        self.assertFalse(self.score_one(leaf("field_equals", "allergy", value="否认"))["met"])
        spaced = complete(allergy="否认药物过敏史 ")
        self.assertFalse(
            score_events(
                make_rubric(criterion("c1", conditions=leaf("field_equals", "allergy", value="否认药物过敏史"))),
                trace_with(spaced),
            )["criteria"][0]["met"]
        )
        empty = complete(instructions="")
        rubric = make_rubric(criterion("c1", conditions=leaf("field_equals", "instructions", value="")))
        self.assertTrue(score_events(rubric, trace_with(empty))["criteria"][0]["met"])

    def test_field_contains_is_case_sensitive_substring(self) -> None:
        snapshot = complete(history="Cough for two days")
        rubric = make_rubric(criterion("c1", conditions=leaf("field_contains", "history", text="cough")))
        self.assertFalse(score_events(rubric, trace_with(snapshot))["criteria"][0]["met"])
        self.assertTrue(self.score_one(leaf("field_contains", "history", text="Cough"), snapshot)["met"])

    def test_field_regex_search_and_flags(self) -> None:
        snapshot = complete(history="Cough\ntwo days")
        self.assertFalse(self.score_one(leaf("field_regex", "history", pattern="cough"), snapshot)["met"])
        matched = self.score_one(leaf("field_regex", "history", pattern="cough", flags="i"), snapshot)
        self.assertTrue(matched["met"])
        self.assertEqual(matched["evidence"][0]["match"], "Cough")
        self.assertFalse(self.score_one(leaf("field_regex", "history", pattern="^two"), snapshot)["met"])
        self.assertTrue(self.score_one(leaf("field_regex", "history", pattern="^two", flags="m"), snapshot)["met"])

    def test_evidence_quote_is_verbatim(self) -> None:
        snapshot = complete(history="两天前开始咳嗽")
        self.assertTrue(self.score_one(leaf("evidence_quote", "history", quote="开始咳嗽"), snapshot)["met"])
        self.assertFalse(self.score_one(leaf("evidence_quote", "history", quote="开始 咳嗽"), snapshot)["met"])

    def test_list_includes_matching(self) -> None:
        snapshot = complete(
            diagnosis=[{"name": "dx-alpha", "certainty": "confirmed"}, {"name": "dx-beta", "certainty": "possible"}],
            prescriptions=[prescription(dose=2.0, days=3)],
        )
        matched = self.score_one(
            leaf("list_includes", "diagnosis", match={"name": "dx-beta", "certainty": "possible"}), snapshot
        )
        self.assertTrue(matched["met"])
        self.assertEqual(matched["evidence"][0]["index"], 1)
        self.assertTrue(
            self.score_one(
                leaf("list_includes", "prescriptions", match={"medication": "med-alpha", "dose": 2}), snapshot
            )["met"]
        )
        self.assertFalse(
            self.score_one(
                leaf("list_includes", "prescriptions", match={"medication": "med-alpha", "dose": "2"}), snapshot
            )["met"]
        )
        self.assertFalse(
            self.score_one(
                leaf("list_includes", "diagnosis", match={"name": "dx-alpha", "certainty": "possible"}), snapshot
            )["met"]
        )

    def test_action_exists_and_absent_status_defaults(self) -> None:
        failed = envelope(
            "tests_ordered",
            action="o-1",
            input={"names": ["test-alpha"]},
            output={"accepted": [], "rejected": [{"index": 0, "reason": "unknown test"}]},
            status="failed",
            errorCode="ALL_REJECTED",
        )
        self.assertFalse(self.score_one(leaf("action_exists", "tests_ordered"), complete(), failed)["met"])
        self.assertTrue(
            self.score_one(leaf("action_exists", "tests_ordered", status="failed"), complete(), failed)["met"]
        )
        self.assertTrue(self.score_one(leaf("action_absent", "tests_ordered"), complete(), failed)["met"])
        self.assertFalse(
            self.score_one(
                leaf("action_absent", "tests_ordered", status=["success", "partial", "failed", "skipped"]),
                complete(),
                failed,
            )["met"]
        )

    def test_action_filters_use_contains_semantics(self) -> None:
        event = envelope(
            "tests_ordered",
            action="o-1",
            input={"names": ["test-alpha", "test-beta"]},
            output={
                "accepted": [{"index": 0, "name": "test-alpha"}, {"index": 1, "name": "test-beta"}],
                "rejected": [],
            },
            status="partial",
        )
        self.assertTrue(
            self.score_one(leaf("action_exists", "tests_ordered", input={"names": ["test-beta"]}), complete(), event)[
                "met"
            ]
        )
        self.assertTrue(
            self.score_one(
                leaf("action_exists", "tests_ordered", output={"accepted": [{"name": "test-beta"}]}), complete(), event
            )["met"]
        )
        self.assertFalse(
            self.score_one(leaf("action_exists", "tests_ordered", input={"names": ["test-gamma"]}), complete(), event)[
                "met"
            ]
        )
        self.assertFalse(
            self.score_one(
                leaf("action_exists", "tests_ordered", output={"rejected": [{"index": 0}]}), complete(), event
            )["met"]
        )
        missing = self.score_one(leaf("action_exists", "treatments_issued"), complete(), event)
        self.assertFalse(missing["met"])
        self.assertEqual(missing["evidence"][0]["count"], 0)
        present = self.score_one(leaf("action_exists", "tests_ordered"), complete(), event)
        self.assertTrue(present["met"])
        self.assertEqual(present["evidence"][0]["count"], 1)

    def test_json_contains(self) -> None:
        self.assertTrue(json_contains({"a": 1, "b": {"c": [2, 3]}}, {"b": {"c": [3]}}))
        self.assertTrue(json_contains({"a": [{"name": "x", "v": 2.0}]}, {"a": [{"v": 2}]}))
        self.assertFalse(json_contains({"a": [{"name": "x"}]}, {"a": [{"name": "y"}]}))
        self.assertFalse(json_contains({"a": 1}, {"a": True}))
        self.assertFalse(json_contains({"a": "1"}, {"a": 1}))
        self.assertFalse(json_contains(None, {}))
        self.assertTrue(json_contains({}, {}))

    def test_nested_and_or(self) -> None:
        conditions = group(
            "and",
            leaf("field_contains", "allergy", text="过敏"),
            group(
                "or",
                leaf("field_contains", "history", text="不存在"),
                leaf("field_equals", "history", value="两天前开始咳嗽"),
            ),
        )
        self.assertTrue(self.score_one(conditions)["met"])
        failing = group(
            "and", leaf("field_contains", "allergy", text="过敏"), leaf("field_contains", "allergy", text="不存在")
        )
        self.assertFalse(self.score_one(failing)["met"])

    def test_evidence_truncation_is_flagged(self) -> None:
        inner = group("and", *[leaf("field_equals", "allergy", value="否认药物过敏史") for _ in range(50)])
        many = group("and", leaf("field_equals", "allergy", value="否认药物过敏史"), inner)
        entry = self.score_one(many)
        self.assertTrue(entry["met"])
        self.assertEqual(len(entry["evidence"]), 50)
        self.assertTrue(entry["evidenceTruncated"])

    def test_evidence_masks_sensitive_text(self) -> None:
        snapshot = complete(history=f"咳嗽 {EMAIL_LIKE} 两天")
        rubric = make_rubric(criterion("c1", conditions=leaf("field_equals", "history", value="无")))
        result = score_events(rubric, trace_with(snapshot))
        self.assertFalse(result["criteria"][0]["met"])
        rendered = json.dumps(result, ensure_ascii=False)
        self.assertNotIn(EMAIL_LIKE, rendered)
        self.assertIn("[EMAIL]", rendered)
        self.assertIn("[EMAIL]", result["criteria"][0]["evidence"][0]["actual"])

    def test_regex_match_inside_sensitive_span_is_masked(self) -> None:
        secret = "x" * 16
        bearer = "Bearer " + secret
        snapshot = complete(history=f"咳嗽 {bearer}")
        rubric = make_rubric(criterion("c1", conditions=leaf("field_regex", "history", pattern="(?<=Bearer )\\S+")))
        result = score_events(rubric, trace_with(snapshot))
        entry = result["criteria"][0]
        self.assertTrue(entry["met"])
        self.assertEqual(entry["evidence"][0]["match"], "[TOKEN]")
        self.assertNotIn(secret, json.dumps(result, ensure_ascii=False))

    def test_masked_slice_uses_whole_text_context(self) -> None:
        secret = "x" * 16
        text = f"咳嗽 Bearer {secret} 两天"
        start = text.index(secret)
        self.assertEqual(masked_slice(text, start, start + len(secret)), "[TOKEN]")
        self.assertEqual(masked_slice(text, start, start + 4), "[TOKEN]")
        self.assertEqual(masked_slice(text, 0, 2), "咳嗽")
        self.assertEqual(masked_slice(text, 0, 0), "")

    def test_judge_quote_inside_sensitive_span_is_masked(self) -> None:
        secret = "x" * 16
        bearer = "Bearer " + secret
        snapshot = complete(history=f"咳嗽 {bearer}")
        rubric = make_rubric(criterion("c1", conditions=leaf("llm_judge", "history", prompt="判断")))
        judge = FakeJudge({"met": True, "quote": secret})
        result = score_events(rubric, trace_with(snapshot), judge=judge)
        self.assertEqual(result["status"], "graded")
        self.assertEqual(result["criteria"][0]["evidence"][0]["quote"], "[TOKEN]")
        self.assertNotIn(secret, json.dumps(result, ensure_ascii=False))

    def test_long_evidence_values_are_clipped(self) -> None:
        needle = "咳" * 500
        rubric = make_rubric(criterion("c1", conditions=leaf("field_contains", "history", text=needle)))
        result = score_events(rubric, trace_with(complete(history=needle)))
        self.assertTrue(result["criteria"][0]["met"])
        self.assertEqual(len(result["criteria"][0]["evidence"][0]["text"]), 201)

    def test_trace_identifiers_are_masked_in_result(self) -> None:
        frozen = parse_rubric(freeze_rubric(rubric_document()))
        events = [
            envelope("chart_snapshot", action=PERSONAL_PATH_LIKE, output=complete(), runId=EMAIL_LIKE),
            envelope(
                "case_submitted",
                action="sub-1",
                output={"timeBudgetExhausted": False, "remainingSeconds": 1},
                runId=EMAIL_LIKE,
            ),
        ]
        result = score_events(frozen, events)
        self.assertEqual(result["runId"], "[EMAIL]")
        self.assertEqual(result["snapshotRef"]["actionId"], "[PATH]")
        rendered = json.dumps(result, ensure_ascii=False)
        self.assertNotIn(EMAIL_LIKE, rendered)
        self.assertNotIn(PERSONAL_PATH_LIKE, rendered)


class JudgeLogicTests(unittest.TestCase):
    def judge_rubric(self, conditions: dict) -> object:
        return make_rubric(criterion("c1", conditions=conditions))

    def test_or_short_circuits_past_a_disabled_judge(self) -> None:
        rubric = self.judge_rubric(
            group("or", leaf("field_contains", "allergy", text="过敏"), leaf("llm_judge", "history", prompt="判断"))
        )
        result = score_events(rubric, trace_with(complete()))
        self.assertEqual(result["status"], "graded")
        self.assertTrue(result["criteria"][0]["met"])
        self.assertEqual(len(result["criteria"][0]["evidence"]), 1)

    def test_and_short_circuits_on_false(self) -> None:
        rubric = self.judge_rubric(
            group("and", leaf("field_contains", "allergy", text="不存在"), leaf("llm_judge", "history", prompt="判断"))
        )
        result = score_events(rubric, trace_with(complete()))
        self.assertEqual(result["status"], "graded")
        self.assertFalse(result["criteria"][0]["met"])

    def test_disabled_judge_needed_makes_result_ungraded(self) -> None:
        rubric = self.judge_rubric(
            group("and", leaf("field_contains", "allergy", text="过敏"), leaf("llm_judge", "history", prompt="判断"))
        )
        result = score_events(rubric, trace_with(complete()))
        check_score_result(result)
        self.assertEqual(result["status"], "ungraded")
        self.assertEqual(result["reason"], "judge_unavailable")
        self.assertIsNone(result["criteria"][0]["met"])
        self.assertEqual(result["criteria"][0]["evidence"][1]["error"], "judge_disabled")
        self.assertEqual(result["criteria"][0]["evidence"][1]["errorCode"], "judge_disabled")

    def test_three_valued_combinations(self) -> None:
        llm = leaf("llm_judge", "history", prompt="判断")
        false_leaf = leaf("field_contains", "allergy", text="不存在")
        true_leaf = leaf("field_contains", "allergy", text="过敏")
        combos = [
            (group("or", llm, false_leaf), None),
            (group("or", llm, true_leaf), True),
            (group("and", llm, false_leaf), False),
            (group("and", llm, true_leaf), None),
        ]
        for conditions, expected in combos:
            rubric = self.judge_rubric(conditions)
            result = score_events(rubric, trace_with(complete()))
            self.assertIs(result["criteria"][0]["met"], expected, conditions)

    def test_judge_verdict_with_verbatim_quote(self) -> None:
        judge = FakeJudge({"met": True, "quote": "咳嗽"})
        rubric = self.judge_rubric(leaf("llm_judge", "history", prompt="是否记录了咳嗽"))
        result = score_events(rubric, trace_with(complete(history="咳嗽两天")), judge=judge)
        self.assertEqual(result["status"], "graded")
        self.assertEqual(result["judgeVersion"], "judge-1")
        entry = result["criteria"][0]
        self.assertTrue(entry["met"])
        self.assertEqual(entry["evidence"][0]["quote"], "咳嗽")
        self.assertEqual(entry["evidence"][0]["judgeVersion"], "judge-1")
        self.assertFalse(entry["evidence"][0]["cached"])
        self.assertEqual(judge.requests[0]["text"], "咳嗽两天")
        self.assertEqual(judge.requests[0]["target"], "history")
        self.assertEqual(judge.requests[0]["prompt"], "是否记录了咳嗽")
        self.assertEqual(judge.requests[0]["rubric"]["hash"], rubric.hash)

    def test_judge_rejections_become_ungraded(self) -> None:
        rubric = self.judge_rubric(leaf("llm_judge", "history", prompt="判断"))
        bad_responses = [
            {"met": True, "quote": ""},
            {"met": True, "quote": "不在文本里"},
            {"met": True, "quote": "x" * 2001},
            {"met": 1, "quote": "咳嗽"},
            {"met": True},
            {"met": True, "quote": "咳嗽", "extra": 1},
            "not-an-object",
        ]
        for response in bad_responses:
            judge = FakeJudge(response)
            result = score_events(rubric, trace_with(complete(history="咳嗽两天")), judge=judge)
            self.assertEqual(result["status"], "ungraded", response)
            self.assertEqual(result["reason"], "judge_unavailable")
            self.assertIsNone(result["rawScore"])
            self.assertEqual(result["criteria"][0]["evidence"][0]["met"], None)
            self.assertIn("error", result["criteria"][0]["evidence"][0])
        for error in (JudgeError("judge timed out"), TimeoutError("slow"), OSError("no space"), RuntimeError("boom")):
            judge = FakeJudge(error=error)
            result = score_events(rubric, trace_with(complete()), judge=judge)
            self.assertEqual(result["reason"], "judge_unavailable")
            self.assertEqual(result["criteria"][0]["evidence"][0]["errorCode"], "judge_failed")
        judge = FakeJudge(error=JudgeError("judge timed out"))
        result = score_events(rubric, trace_with(complete()), judge=judge)
        self.assertEqual(result["criteria"][0]["evidence"][0]["error"], "judge failed")

    def test_empty_target_is_decided_false_without_calling_judge(self) -> None:
        rubric = self.judge_rubric(leaf("llm_judge", "history", prompt="判断"))
        judge = FakeJudge({"met": True, "quote": "x"})
        result = score_events(rubric, trace_with(complete(history="")), judge=judge)
        self.assertEqual(result["status"], "graded")
        self.assertFalse(result["criteria"][0]["met"])
        self.assertFalse(result["criteria"][0]["possible"])
        self.assertEqual(result["criteria"][0]["evidence"][0]["errorCode"], "target_text_empty")
        self.assertEqual(judge.calls, 0)
        without = score_events(rubric, trace_with(complete(history="")))
        self.assertFalse(without["criteria"][0]["met"])

    def test_judge_exception_with_broken_str_is_contained(self) -> None:
        class BrokenError(Exception):
            def __str__(self) -> str:
                raise RuntimeError("cannot stringify")

        rubric = self.judge_rubric(leaf("llm_judge", "history", prompt="判断"))
        result = score_events(rubric, trace_with(complete()), judge=FakeJudge(error=BrokenError()))
        self.assertEqual(result["status"], "ungraded")
        self.assertEqual(result["reason"], "judge_unavailable")
        self.assertEqual(result["criteria"][0]["evidence"][0]["errorCode"], "judge_failed")

    def test_possible_distinguishes_soft_and_hard_unknowns(self) -> None:
        rubric = self.judge_rubric(leaf("llm_judge", "history", prompt="判断"))
        soft = score_events(rubric, trace_with(complete()))
        self.assertIsNone(soft["criteria"][0]["met"])
        self.assertTrue(soft["criteria"][0]["possible"])
        hard = score_events(rubric, trace_with(complete(history="x" * 100_001)))
        self.assertIsNone(hard["criteria"][0]["met"])
        self.assertFalse(hard["criteria"][0]["possible"])

    def test_judge_not_met_with_empty_or_verbatim_quote(self) -> None:
        rubric = self.judge_rubric(leaf("llm_judge", "history", prompt="判断"))
        for quote in ("", "咳嗽"):
            judge = FakeJudge({"met": False, "quote": quote})
            result = score_events(rubric, trace_with(complete(history="咳嗽两天")), judge=judge)
            self.assertEqual(result["status"], "graded")
            self.assertFalse(result["criteria"][0]["met"])

    def test_judge_skipped_when_short_circuited(self) -> None:
        judge = FakeJudge({"met": True, "quote": "过敏"})
        rubric = self.judge_rubric(
            group("or", leaf("field_contains", "allergy", text="过敏"), leaf("llm_judge", "history", prompt="判断"))
        )
        result = score_events(rubric, trace_with(complete()), judge=judge)
        self.assertEqual(result["status"], "graded")
        self.assertEqual(judge.calls, 0)

    def test_long_target_text_is_ungraded_even_with_a_judge(self) -> None:
        rubric = self.judge_rubric(leaf("llm_judge", "history", prompt="判断"))
        judge = FakeJudge({"met": True, "quote": "x"})
        result = score_events(rubric, trace_with(complete(history="x" * 100_001)), judge=judge)
        self.assertEqual(result["reason"], "judge_unavailable")
        self.assertEqual(judge.calls, 0)
        self.assertEqual(result["criteria"][0]["evidence"][0]["errorCode"], "target_text_too_long")
        without = score_events(rubric, trace_with(complete(history="x" * 100_001)))
        self.assertEqual(without["criteria"][0]["evidence"][0]["errorCode"], "target_text_too_long")

    def test_left_to_right_order_calls_judge_before_a_later_true(self) -> None:
        judge = FakeJudge({"met": False, "quote": ""})
        rubric = self.judge_rubric(
            group("or", leaf("llm_judge", "history", prompt="判断"), leaf("field_contains", "allergy", text="过敏"))
        )
        result = score_events(rubric, trace_with(complete()), judge=judge)
        self.assertEqual(result["status"], "graded")
        self.assertTrue(result["criteria"][0]["met"])
        self.assertEqual(judge.calls, 1)


class JudgeCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self.rubric = make_rubric(criterion("c1", conditions=leaf("llm_judge", "history", prompt="判断")))
        self.events = trace_with(complete(history="咳嗽两天"))

    def test_cache_hit_avoids_calling_judge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "cache"
            cache = JudgeCache(directory)
            judge = FakeJudge({"met": True, "quote": "咳嗽"})
            first = score_events(self.rubric, self.events, judge=judge, cache=cache)
            self.assertEqual(judge.calls, 1)
            self.assertFalse(first["criteria"][0]["evidence"][0]["cached"])
            second = score_events(self.rubric, self.events, judge=judge, cache=cache)
            self.assertEqual(judge.calls, 1)
            self.assertTrue(second["criteria"][0]["evidence"][0]["cached"])
            self.assertEqual(first["rawScore"], second["rawScore"])
            files = list(directory.iterdir())
            self.assertEqual(len(files), 1)
            self.assertTrue(files[0].is_file())
            entry_text = files[0].read_text(encoding="utf-8")
            self.assertNotIn("咳嗽", entry_text)
            entry = json.loads(entry_text)
            self.assertEqual(set(entry), {"key", "met", "quoteStart", "quoteEnd", "quoteHash", "checksum"})
            self.assertEqual(stat.S_IMODE(files[0].stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)

    def test_version_and_rubric_and_snapshot_change_the_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = JudgeCache(Path(tmp) / "cache")
            judge = FakeJudge({"met": True, "quote": "咳嗽"}, version="judge-1")
            score_events(self.rubric, self.events, judge=judge, cache=cache)
            judge2 = FakeJudge({"met": True, "quote": "咳嗽"}, version="judge-2")
            result = score_events(self.rubric, self.events, judge=judge2, cache=cache)
            self.assertEqual(judge2.calls, 1)
            self.assertEqual(result["criteria"][0]["evidence"][0]["judgeVersion"], "judge-2")
            changed = parse_rubric(
                freeze_rubric(
                    rubric_document(criterion("c1", conditions=leaf("llm_judge", "history", prompt="判断")), version=2)
                )
            )
            judge3 = FakeJudge({"met": True, "quote": "咳嗽"})
            score_events(changed, self.events, judge=judge3, cache=cache)
            self.assertEqual(judge3.calls, 1)
            other_events = trace_with(complete(history="咳嗽三天"))
            judge4 = FakeJudge({"met": True, "quote": "咳嗽"})
            score_events(self.rubric, other_events, judge=judge4, cache=cache)
            self.assertEqual(judge4.calls, 1)
            self.assertEqual(len(list(cache.directory.iterdir())), 4)

    def test_corrupt_or_wrong_cache_entry_is_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "cache"
            cache = JudgeCache(directory)
            judge = FakeJudge({"met": True, "quote": "咳嗽"})
            score_events(self.rubric, self.events, judge=judge, cache=cache)
            path = next(directory.iterdir())
            path.write_text("not json", encoding="utf-8")
            score_events(self.rubric, self.events, judge=judge, cache=cache)
            self.assertEqual(judge.calls, 2)
            key = path.stem
            bad_span = {
                "key": key,
                "met": True,
                "quoteStart": 0,
                "quoteEnd": 1,
                "quoteHash": hashlib.sha256("咳嗽".encode()).hexdigest(),
            }
            path.write_text(json.dumps(bad_span), encoding="utf-8")
            score_events(self.rubric, self.events, judge=judge, cache=cache)
            self.assertEqual(judge.calls, 3)
            wrong_key = {
                "key": "another",
                "met": True,
                "quoteStart": 0,
                "quoteEnd": 2,
                "quoteHash": hashlib.sha256("咳嗽".encode()).hexdigest(),
            }
            path.write_text(json.dumps(wrong_key), encoding="utf-8")
            score_events(self.rubric, self.events, judge=judge, cache=cache)
            self.assertEqual(judge.calls, 4)
            empty_but_met = {"key": key, "met": True, "quoteStart": None, "quoteEnd": None, "quoteHash": None}
            path.write_text(json.dumps(empty_but_met), encoding="utf-8")
            score_events(self.rubric, self.events, judge=judge, cache=cache)
            self.assertEqual(judge.calls, 5)
            path.write_bytes(b"{" + b" " * 70_000 + b"}")
            score_events(self.rubric, self.events, judge=judge, cache=cache)
            self.assertEqual(judge.calls, 6)

    def test_cache_stores_span_not_quote_and_masks_sensitive_quote(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "cache"
            cache = JudgeCache(directory)
            text = f"咳嗽 {EMAIL_LIKE} 两天"
            rubric = make_rubric(criterion("c1", conditions=leaf("llm_judge", "history", prompt="判断")))
            judge = FakeJudge({"met": True, "quote": EMAIL_LIKE})
            result = score_events(rubric, trace_with(complete(history=text)), judge=judge, cache=cache)
            self.assertEqual(result["status"], "graded")
            self.assertEqual(result["criteria"][0]["evidence"][0]["quote"], "[EMAIL]")
            raw = next(directory.iterdir()).read_text(encoding="utf-8")
            self.assertNotIn(EMAIL_LIKE, raw)
            self.assertNotIn("咳嗽", raw)
            self.assertIn("quoteHash", raw)
            second = score_events(rubric, trace_with(complete(history=text)), judge=judge, cache=cache)
            self.assertEqual(judge.calls, 1)
            self.assertTrue(second["criteria"][0]["evidence"][0]["cached"])
            self.assertEqual(second["criteria"][0]["evidence"][0]["quote"], "[EMAIL]")

    def test_cache_refuses_symlinks_fifos_and_protected_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "cache"
            directory.mkdir()
            key = "a" * 64
            target = Path(tmp) / "target.json"
            target.write_text("{}", encoding="utf-8")
            os.symlink(target, directory / f"{key}.json")
            cache = JudgeCache(directory)
            self.assertIsNone(cache.get(key, "text"))
            with self.assertRaises(ValueError):
                cache.put(key, {"met": True, "quote": "text"}, "text")
            self.assertEqual(target.read_text(encoding="utf-8"), "{}")
            with self.assertRaises(ValueError):
                cache.get("../escape", "text")
            if hasattr(os, "mkfifo"):
                fifo_key = "c" * 64
                os.mkfifo(directory / f"{fifo_key}.json")
                self.assertIsNone(cache.get(fifo_key, "text"))
                with self.assertRaises(ValueError):
                    cache.put(fifo_key, {"met": True, "quote": "text"}, "text")
                self.assertTrue(stat.S_ISFIFO(os.lstat(directory / f"{fifo_key}.json").st_mode))
            protected_key = "b" * 64
            protected = directory / f"{protected_key}.json"
            protected.write_text("{}", encoding="utf-8")
            guarded = JudgeCache(directory, protected=[protected])
            self.assertIsNone(guarded.get(protected_key, "咳嗽两天"))
            with self.assertRaises(ValueError):
                guarded.put(protected_key, {"met": True, "quote": "咳嗽"}, "咳嗽两天")
            self.assertEqual(protected.read_text(encoding="utf-8"), "{}")

    def test_cache_directory_and_checksum_safety(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real = root / "real"
            real.mkdir(mode=0o700)
            link = root / "link"
            os.symlink(real, link)
            linked = JudgeCache(link)
            self.assertIsNone(linked.get("a" * 64, "咳嗽两天"))
            with self.assertRaises(ValueError):
                linked.put("a" * 64, {"met": True, "quote": "咳嗽"}, "咳嗽两天")
            self.assertEqual(list(real.iterdir()), [])

            open_dir = root / "open"
            open_dir.mkdir(mode=0o777)
            os.chmod(open_dir, 0o777)
            shared = JudgeCache(open_dir)
            self.assertIsNone(shared.get("a" * 64, "咳嗽两天"))
            with self.assertRaises(ValueError):
                shared.put("a" * 64, {"met": True, "quote": "咳嗽"}, "咳嗽两天")

            normalized = JudgeCache(root / "missing" / ".." / "cache")
            self.assertEqual(normalized.directory, root / "cache")
            key = "d" * 64
            normalized.put(key, {"met": False, "quote": "咳嗽"}, "咳嗽两天")
            self.assertFalse((root / "missing").exists())
            self.assertEqual(normalized.get(key, "咳嗽两天"), {"met": False, "quote": "咳嗽"})
            path = normalized.directory / f"{key}.json"
            entry = json.loads(path.read_text(encoding="utf-8"))
            entry["met"] = True
            path.write_text(json.dumps(entry), encoding="utf-8")
            self.assertIsNone(normalized.get(key, "咳嗽两天"))

    def test_cache_key_binds_all_parts(self) -> None:
        base = cache_key("a" * 64, "b" * 64, "v1", "c1", "cond")
        self.assertEqual(len(base), 64)
        self.assertNotEqual(base, cache_key("a" * 64, "b" * 64, "v2", "c1", "cond"))
        self.assertNotEqual(base, cache_key("a" * 64, "b" * 64, "v1", "c2", "cond"))
        self.assertNotEqual(base, cache_key("a" * 64, "b" * 64, "v1", "c1", "cond2"))
        self.assertNotEqual(
            cache_key("a" * 64, "b" * 64, "v\nx", "y", "cond"),
            cache_key("a" * 64, "b" * 64, "v", "x\ny", "cond"),
        )


class SubprocessJudgeTests(unittest.TestCase):
    def test_verdict_verification(self) -> None:
        self.assertEqual(verify_verdict({"met": True, "quote": "咳嗽"}, "咳嗽两天"), {"met": True, "quote": "咳嗽"})
        self.assertEqual(verify_verdict({"met": False, "quote": ""}, "咳嗽两天"), {"met": False, "quote": ""})
        with self.assertRaises(JudgeError):
            verify_verdict({"met": True, "quote": "感冒"}, "咳嗽两天")
        with self.assertRaises(JudgeError):
            verify_verdict({"met": False, "quote": "感冒"}, "咳嗽两天")

    def test_subprocess_success(self) -> None:
        script = (
            "import json, sys\n"
            "request = json.load(sys.stdin)\n"
            "print(json.dumps({'met': True, 'quote': request['text'][:2]}, ensure_ascii=False))\n"
        )
        judge = SubprocessJudge([sys.executable, "-c", script], "fake-v1", timeout=10)
        self.assertEqual(judge.version, "fake-v1")
        response = judge.judge({"text": "咳嗽两天"})
        self.assertEqual(verify_verdict(response, "咳嗽两天"), {"met": True, "quote": "咳嗽"})

    def test_subprocess_ignores_large_stderr(self) -> None:
        script = (
            "import json, sys\n"
            "sys.stderr.write('e' * 200000)\n"
            "print(json.dumps({'met': True, 'quote': '咳嗽'}, ensure_ascii=False))\n"
        )
        judge = SubprocessJudge([sys.executable, "-c", script], "fake-v1", timeout=10)
        response = judge.judge({"text": "咳嗽两天"})
        self.assertEqual(verify_verdict(response, "咳嗽两天"), {"met": True, "quote": "咳嗽"})

    def test_subprocess_failures(self) -> None:
        cases = [
            ([sys.executable, "-c", "import sys; sys.exit(3)"], "status 3"),
            ([sys.executable, "-c", "print('not json')"], "valid JSON"),
            ([sys.executable, "-c", "print('x' * 70000)"], "too large"),
            ([sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'\\xff')"], "UTF-8"),
            ([sys.executable, "-c", "import time; time.sleep(5)"], "timed out"),
            ([sys.executable, "-c", "import sys; sys.stdin.read(); sys.exit(1)"], "status 1"),
            (["definitely-not-a-real-command-xyz"], "cannot start"),
        ]
        for argv, expected in cases:
            timeout = 0.3 if "sleep" in argv[-1] else 10
            judge = SubprocessJudge(argv, "fake-v1", timeout=timeout)
            with self.assertRaises(JudgeError) as raised:
                judge.judge({"text": "咳嗽两天"})
            self.assertIn(expected, str(raised.exception), argv)

    def test_subprocess_rejects_unencodable_request(self) -> None:
        judge = SubprocessJudge([sys.executable, "-c", "pass"], "fake-v1")
        with self.assertRaises(JudgeError):
            judge.judge({"text": "咳嗽" + chr(0xD800)})

    def test_subprocess_rejects_request_not_fully_sent(self) -> None:
        script = (
            "import json, sys\nsys.stdin.close()\nprint(json.dumps({'met': False, 'quote': ''}))\nsys.stdout.flush()\n"
        )
        judge = SubprocessJudge([sys.executable, "-c", script], "fake-v1", timeout=10)
        with self.assertRaises(JudgeError) as raised:
            judge.judge({"text": "x" * 100_000})
        self.assertIn("did not receive", str(raised.exception))

    def test_subprocess_kills_promptly_on_overflow(self) -> None:
        script = "import sys, time\nsys.stdout.write('x' * 65537)\nsys.stdout.flush()\ntime.sleep(5)\n"
        judge = SubprocessJudge([sys.executable, "-c", script], "fake-v1", timeout=5)
        started = time.monotonic()
        with self.assertRaises(JudgeError) as raised:
            judge.judge({"text": "咳嗽两天"})
        self.assertIn("too large", str(raised.exception))
        self.assertLess(time.monotonic() - started, 2.0)

    def test_subprocess_does_not_block_on_inherited_pipes(self) -> None:
        script = (
            "import json, subprocess, sys\n"
            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(2)'], stdout=subprocess.DEVNULL)\n"
            "print(json.dumps({'met': False, 'quote': ''}))\n"
            "sys.stdout.flush()\n"
        )
        judge = SubprocessJudge([sys.executable, "-c", script], "fake-v1", timeout=10)
        started = time.monotonic()
        with self.assertRaises(JudgeError):
            judge.judge({"text": "x" * 100_000})
        self.assertLess(time.monotonic() - started, 2.0)

    def test_subprocess_construction_validation(self) -> None:
        with self.assertRaises(ValueError):
            SubprocessJudge([], "v1")
        with self.assertRaises(ValueError):
            SubprocessJudge([""], "v1")
        with self.assertRaises(ValueError):
            SubprocessJudge(["python"], "")
        with self.assertRaises(ValueError):
            SubprocessJudge(["python"], "v1", timeout=0)
        with self.assertRaises(ValueError):
            SubprocessJudge(["python"], "v1", timeout=601)
        with self.assertRaises(ValueError):
            SubprocessJudge(["python"], "v1", timeout=float("nan"))
        with self.assertRaises(ValueError):
            SubprocessJudge(["python"], "v1", timeout=True)


class PreconditionTests(unittest.TestCase):
    def test_score_requires_frozen_valid_rubric(self) -> None:
        draft = parse_rubric(rubric_document())
        with self.assertRaises(ValueError):
            score_events(draft, [])
        frozen = parse_rubric(freeze_rubric(rubric_document()))
        self.assertEqual(score_events(frozen, [])["status"], "ungraded")
        tampered = replace(frozen, hash="0" * 64)
        with self.assertRaises(ValueError):
            score_events(tampered, [])
        with self.assertRaises(ValueError):
            score_events("not a rubric", [])  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            score_events(frozen, "not a list")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            score_events(frozen, [1])  # type: ignore[list-item]
        with self.assertRaises(ValueError):
            score_events(frozen, [], judge=object())  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            score_events(frozen, [], cache=object())  # type: ignore[arg-type]

    def test_mixed_run_ids_are_rejected(self) -> None:
        frozen = parse_rubric(freeze_rubric(rubric_document()))
        events = [
            envelope(
                "tests_ordered", action="o-1", input={"names": ["test-alpha"]}, output={"accepted": [], "rejected": []}
            ),
            envelope("chart_snapshot", action="snap-1", output=complete(), runId="run-b"),
            envelope(
                "case_submitted",
                action="sub-1",
                output={"timeBudgetExhausted": False, "remainingSeconds": 1},
                runId="run-b",
            ),
        ]
        events[0]["runId"] = "run-a"
        with self.assertRaises(ValueError):
            score_events(frozen, events)

    def test_agent_source_events_are_ignored(self) -> None:
        frozen = parse_rubric(
            freeze_rubric(
                rubric_document(
                    criterion(
                        "c1",
                        conditions=leaf("action_exists", "tests_ordered", input={"names": ["test-alpha"]}),
                    )
                )
            )
        )
        agent_order = envelope(
            "tests_ordered",
            action="o-agent",
            input={"names": ["test-alpha"]},
            output={"accepted": [{"index": 0, "name": "test-alpha"}], "rejected": []},
            source="agent",
            runId="run-agent",
        )
        result = score_events(frozen, trace_with(complete(), agent_order))
        self.assertEqual(result["status"], "graded")
        self.assertFalse(result["criteria"][0]["met"])
        self.assertEqual(result["runId"], "run-test")
        server_order = envelope(
            "tests_ordered",
            action="o-server",
            input={"names": ["test-alpha"]},
            output={"accepted": [{"index": 0, "name": "test-alpha"}], "rejected": []},
            source="server",
        )
        self.assertTrue(score_events(frozen, trace_with(complete(), server_order))["criteria"][0]["met"])
        unknown_source = envelope(
            "tests_ordered",
            action="o-other",
            input={"names": ["test-alpha"]},
            output={"accepted": [{"index": 0, "name": "test-alpha"}], "rejected": []},
            source="mirror",
        )
        self.assertFalse(score_events(frozen, trace_with(complete(), unknown_source))["criteria"][0]["met"])

    def test_agent_marked_snapshot_is_ignored(self) -> None:
        frozen = parse_rubric(freeze_rubric(rubric_document()))
        agent_snapshot = envelope(
            "chart_snapshot", action="snap-agent", output=complete(allergy="别的"), source="agent"
        )
        result = score_events(frozen, [agent_snapshot, *trace_with(complete())])
        self.assertEqual(result["criteria"][0]["met"], True)
        self.assertEqual(result["snapshotRef"]["actionId"], "snap-1")

    def test_replaced_derived_fields_cannot_change_scoring(self) -> None:
        rubric = make_rubric(
            criterion(
                "c-critical",
                clinicalImpact=3,
                taskCentrality=0,
                category="safety",
                conditions=leaf("field_contains", "allergy", text="关键信息"),
            ),
            criterion("c-met"),
        )
        original = score_events(rubric, trace_with(complete()))
        self.assertEqual(original["finalScore"], 0.16)
        self.assertFalse(original["passed"])
        self.assertEqual(original["criticalMissed"], ["c-critical"])
        tampered_criteria = (
            replace(rubric.criteria[0], critical=False),
            replace(rubric.criteria[1], weight=0),
        )
        tampered = replace(rubric, criteria=tampered_criteria)
        again = score_events(tampered, trace_with(complete()))
        self.assertEqual(again["criticalMissed"], ["c-critical"])
        self.assertEqual(again["finalScore"], 0.16)
        regex_rubric = make_rubric(criterion("c1", conditions=leaf("field_regex", "allergy", pattern="过敏")))
        import re

        condition = regex_rubric.criteria[0].conditions.items[0]
        changed_condition = replace(condition, pattern=re.compile("never"))
        changed_rubric = replace(
            regex_rubric,
            criteria=(
                replace(
                    regex_rubric.criteria[0],
                    conditions=replace(regex_rubric.criteria[0].conditions, items=(changed_condition,)),
                ),
            ),
        )
        self.assertTrue(score_events(changed_rubric, trace_with(complete()))["criteria"][0]["met"])

    def test_unverified_frozen_object_is_rejected(self) -> None:
        frozen_doc = freeze_rubric(rubric_document())
        tampered_doc = {**frozen_doc, "criteria": [criterion("c1", title="改过的标题")]}
        unchecked = parse_rubric(tampered_doc, verify_hash=False, require_frozen=True)
        self.assertFalse(unchecked.verified)
        with self.assertRaises(ValueError):
            score_events(unchecked, trace_with(complete()))
        forged = replace(unchecked, verified=True)
        with self.assertRaises(ValueError):
            score_events(forged, trace_with(complete()))

    def test_nested_param_mutation_is_rejected(self) -> None:
        frozen = parse_rubric(
            freeze_rubric(
                rubric_document(criterion("c1", conditions=leaf("field_equals", "allergy", value="否认药物过敏史")))
            )
        )
        condition = frozen.criteria[0].conditions.items[0]
        condition.params["value"] = "别的"  # type: ignore[index]
        with self.assertRaises(ValueError):
            score_events(frozen, trace_with(complete()))

    def test_malformed_event_status_is_rejected(self) -> None:
        frozen = parse_rubric(freeze_rubric(rubric_document()))
        bad = envelope(
            "tests_ordered",
            action="o-1",
            input={"names": ["test-alpha"]},
            output={"accepted": [], "rejected": []},
            status=[],
        )
        events = [bad, *trace_with(complete())]
        with self.assertRaises(ValueError):
            score_events(frozen, events)

    def test_snapshot_hash_is_canonical(self) -> None:
        first = {"a": 1, "b": [1, 2]}
        second = {"b": [1, 2], "a": 1}
        self.assertEqual(snapshot_hash(first), snapshot_hash(second))
        self.assertNotEqual(snapshot_hash(first), snapshot_hash({"a": 2, "b": [1, 2]}))

    def test_condition_key_is_canonical(self) -> None:
        rubric = parse_rubric(
            rubric_document(
                criterion("c1", conditions=leaf("action_exists", "tests_ordered", input={"names": ["a"], "x": 1}))
            )
        )
        condition = rubric.criteria[0].conditions.items[0]
        self.assertEqual(condition_key(condition), condition_key(condition))
        self.assertIn('"kind":"action_exists"', condition_key(condition))


class CheckScoreResultTests(unittest.TestCase):
    def setUp(self) -> None:
        rubric = make_rubric(criterion("c1"))
        self.result = score_events(rubric, trace_with(complete()))

    def test_valid_graded_and_ungraded_pass(self) -> None:
        check_score_result(self.result)
        draft = parse_rubric(rubric_document())
        # An ungraded result still comes from a frozen rubric and carries null scores.
        frozen = parse_rubric(freeze_rubric(rubric_document()))
        ungraded = score_events(frozen, [])
        check_score_result(ungraded)
        self.assertEqual(draft.frozen, False)

    def test_malformed_results_raise(self) -> None:
        mutations = [
            lambda doc: [],
            lambda doc: {**doc, "scoreVersion": 2},
            lambda doc: {**doc, "status": "partial"},
            lambda doc: {**doc, "rubricId": ""},
            lambda doc: {**doc, "rubricVersion": 0},
            lambda doc: {**doc, "rubricHash": "short"},
            lambda doc: {**doc, "snapshotHash": "short"},
            lambda doc: {**doc, "snapshotHash": "A" * 64},
            lambda doc: {**doc, "runId": 5},
            lambda doc: {**doc, "snapshotRef": []},
            lambda doc: {**doc, "rawScore": 1.5},
            lambda doc: {**doc, "rawScore": True},
            lambda doc: {**doc, "finalScore": None},
            lambda doc: {**doc, "passed": "yes"},
            lambda doc: {**doc, "criticalMissed": "c1"},
            lambda doc: {**doc, "totalWeight": 0},
            lambda doc: {**doc, "metWeight": 100},
            lambda doc: {**doc, "reason": "something"},
            lambda doc: {**doc, "criteria": []},
            lambda doc: {**doc, "criteria": [{"id": "c1"}]},
            lambda doc: {**doc, "status": "ungraded", "reason": None},
            lambda doc: {**doc, "status": "ungraded", "reason": ""},
            lambda doc: {**doc, "status": "ungraded", "reason": "missing_snapshot"},
        ]
        for mutate in mutations:
            document = json.loads(json.dumps(self.result))
            broken = mutate(document)
            with self.assertRaises(ValueError, msg=document):
                check_score_result(broken)

    def test_graded_requires_boolean_met_per_criterion(self) -> None:
        broken = json.loads(json.dumps(self.result))
        broken["criteria"][0]["met"] = None
        with self.assertRaises(ValueError):
            check_score_result(broken)

    def test_inconsistent_graded_results_raise(self) -> None:
        mutations = [
            lambda doc: {**doc, "scoreVersion": True},
            lambda doc: {**doc, "rawScore": 0.0},
            lambda doc: {**doc, "finalScore": 0.0},
            lambda doc: {**doc, "passed": False},
            lambda doc: {**doc, "criticalMissed": ["ghost"]},
            lambda doc: {**doc, "metWeight": doc["totalWeight"] - 1},
            lambda doc: {**doc, "snapshotHash": None},
            lambda doc: {**doc, "snapshotRef": None},
            lambda doc: {**doc, "criteria": [{**doc["criteria"][0], "weight": 0}]},
            lambda doc: {**doc, "criteria": [{**doc["criteria"][0], "category": "billing"}]},
            lambda doc: {**doc, "criteria": [{**doc["criteria"][0], "critical": True}]},
            lambda doc: {
                **doc,
                "criteria": [{**doc["criteria"][0], "evidence": [{"kind": "field_equals", "target": "allergy"}]}],
            },
            lambda doc: {
                **doc,
                "criteria": [{key: value for key, value in doc["criteria"][0].items() if key != "met"}],
            },
            lambda doc: {
                **doc,
                "criteria": [{key: value for key, value in doc["criteria"][0].items() if key != "possible"}],
            },
        ]
        for mutate in mutations:
            document = json.loads(json.dumps(self.result))
            with self.assertRaises(ValueError, msg=str(mutate)):
                check_score_result(mutate(document))

    def test_evidence_and_possible_consistency(self) -> None:
        document = json.loads(json.dumps(self.result))
        broken = json.loads(json.dumps(document))
        broken["criteria"][0]["evidence"][0]["met"] = False
        with self.assertRaises(ValueError):
            check_score_result(broken)
        broken = json.loads(json.dumps(document))
        broken["criteria"][0]["possible"] = False
        with self.assertRaises(ValueError):
            check_score_result(broken)
        broken = json.loads(json.dumps(document))
        broken["criteria"][0]["evidenceTruncated"] = True
        with self.assertRaises(ValueError):
            check_score_result(broken)
        frozen = parse_rubric(freeze_rubric(rubric_document()))
        missing = score_events(frozen, [])
        broken = json.loads(json.dumps(missing))
        broken["criteria"][0]["met"] = True
        broken["criteria"][0]["possible"] = True
        with self.assertRaises(ValueError):
            check_score_result(broken)
        broken = json.loads(json.dumps(missing))
        broken["criteria"][0]["evidence"] = [{"kind": "field_equals", "target": "allergy", "met": None}]
        with self.assertRaises(ValueError):
            check_score_result(broken)
        invalid = score_events(
            frozen,
            [
                envelope("chart_snapshot", action="snap-1", output={}),
                envelope(
                    "case_submitted",
                    action="sub-1",
                    output={"timeBudgetExhausted": False, "remainingSeconds": 1},
                ),
            ],
        )
        broken = json.loads(json.dumps(invalid))
        broken["snapshotRef"] = None
        with self.assertRaises(ValueError):
            check_score_result(broken)

    def test_ungraded_snapshot_and_reason_consistency(self) -> None:
        frozen = parse_rubric(freeze_rubric(rubric_document()))
        missing = score_events(frozen, [])
        check_score_result(missing)
        bad_missing = [
            {**missing, "snapshotHash": "a" * 64},
            {**missing, "snapshotRef": {"actionId": "x", "ts": None}},
        ]
        for document in bad_missing:
            with self.assertRaises(ValueError):
                check_score_result(document)
        invalid = score_events(
            frozen,
            [
                envelope("chart_snapshot", action="snap-1", output={}),
                envelope(
                    "case_submitted",
                    action="sub-1",
                    output={"timeBudgetExhausted": False, "remainingSeconds": 1},
                ),
            ],
        )
        self.assertEqual(invalid["reason"], "invalid_snapshot")
        check_score_result(invalid)
        with self.assertRaises(ValueError):
            check_score_result({**invalid, "snapshotHash": "a" * 64})
        llm_rubric = make_rubric(criterion("c1", conditions=leaf("llm_judge", "history", prompt="判断")))
        undecided = score_events(llm_rubric, trace_with(complete()))
        self.assertEqual(undecided["reason"], "judge_unavailable")
        check_score_result(undecided)
        with self.assertRaises(ValueError):
            check_score_result({**undecided, "snapshotHash": None})


class DocumentationExampleTests(unittest.TestCase):
    def test_documentation_json_examples_are_valid(self) -> None:
        text = (Path(__file__).resolve().parent.parent / "docs" / "rubric-and-scoring.md").read_text(encoding="utf-8")
        blocks = re.findall(r"```json\n(.*?)```", text, re.S)
        trace_blocks = re.findall(r"```jsonl\n(.*?)```", text, re.S)
        self.assertGreaterEqual(len(blocks), 2)
        self.assertEqual(len(trace_blocks), 1)
        rubric_doc = json.loads(blocks[0])
        rubric = parse_rubric(freeze_rubric(rubric_doc))
        events = [json.loads(line) for line in trace_blocks[0].splitlines() if line.strip()]
        from clinic_eval.validate import validate

        self.assertEqual(validate(events)[0], [])
        result = score_events(rubric, events)
        check_score_result(result)
        score_doc = next(json.loads(block) for block in blocks if '"scoreVersion"' in block)
        self.assertEqual(result, score_doc)
        self.assertEqual(score_doc["rubricHash"], rubric.hash)


class ScoreCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.events = trace_with(complete(history="咳嗽两天"))
        self.trace = self.root / "trace.jsonl"
        write_jsonl(self.trace, self.events)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def write_rubric(self, document: dict, name: str = "rubric.json") -> Path:
        path = self.root / name
        dump_json(path, document)
        return path

    def test_cli_scores_and_writes_default_output(self) -> None:
        rubric = self.write_rubric(freeze_rubric(rubric_document(criterion("c1"))))
        code, output = run_cli("score", "--rubric", str(rubric), "--trace", str(self.trace))
        self.assertEqual(code, 0, output)
        result_path = self.trace.with_suffix(".score.json")
        self.assertTrue(result_path.is_file())
        result = load_json(result_path)
        check_score_result(result)
        self.assertEqual(result["status"], "graded")
        self.assertEqual(result["rawScore"], 1.0)
        self.assertIn('"status": "graded"', output)

    def test_cli_refuses_to_overwrite_a_different_rubric_result(self) -> None:
        v1 = self.write_rubric(freeze_rubric(rubric_document(criterion("c1"))), "rubric-v1.json")
        code, output = run_cli("score", "--rubric", str(v1), "--trace", str(self.trace))
        self.assertEqual(code, 0, output)
        result_path = self.trace.with_suffix(".score.json")
        first = result_path.read_bytes()
        v2_doc = freeze_rubric(rubric_document(criterion("c1", title="第二版"), version=2))
        v2 = self.write_rubric(v2_doc, "rubric-v2.json")
        code, output = run_cli("score", "--rubric", str(v2), "--trace", str(self.trace))
        self.assertEqual(code, 2)
        self.assertIn("different rubric hash", output)
        self.assertEqual(result_path.read_bytes(), first)
        code, output = run_cli("score", "--rubric", str(v1), "--trace", str(self.trace))
        self.assertEqual(code, 0, output)
        other = self.root / "v2-score.json"
        code, output = run_cli("score", "--rubric", str(v2), "--trace", str(self.trace), "--output", str(other))
        self.assertEqual(code, 0, output)
        self.assertNotEqual(load_json(other)["rubricHash"], load_json(result_path)["rubricHash"])
        corrupt = self.root / "corrupt.json"
        corrupt.write_text("not json", encoding="utf-8")
        code, output = run_cli("score", "--rubric", str(v1), "--trace", str(self.trace), "--output", str(corrupt))
        self.assertEqual(code, 2)
        self.assertIn("not a score result", output)
        self.assertEqual(corrupt.read_text(encoding="utf-8"), "not json")

    def test_cli_normalizes_output_path_before_overwrite_check(self) -> None:
        v1 = self.write_rubric(freeze_rubric(rubric_document(criterion("c1"))), "v1.json")
        output = self.root / "score.json"
        code, printed = run_cli("score", "--rubric", str(v1), "--trace", str(self.trace), "--output", str(output))
        self.assertEqual(code, 0, printed)
        before = output.read_bytes()
        v2 = self.write_rubric(freeze_rubric(rubric_document(criterion("c1", title="第二版"), version=2)), "v2.json")
        tricky = self.root / "missing" / ".." / "score.json"
        code, printed = run_cli("score", "--rubric", str(v2), "--trace", str(self.trace), "--output", str(tricky))
        self.assertEqual(code, 2)
        self.assertIn("different rubric hash", printed)
        self.assertEqual(output.read_bytes(), before)
        self.assertFalse((self.root / "missing").exists())

    def test_commit_refuses_concurrent_creation_and_changed_identity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output = root / "score.json"
            output.write_text("original", encoding="utf-8")
            with self.assertRaises(ValueError) as raised:
                _commit_result(output, {"a": 1}, None)
            self.assertIn("appeared", str(raised.exception))
            self.assertEqual(output.read_text(encoding="utf-8"), "original")
            info = os.lstat(output)
            replacement = root / "replacement"
            replacement.write_text("replaced", encoding="utf-8")
            os.replace(replacement, output)
            digest = hashlib.sha256(b"original").hexdigest()
            with self.assertRaises(ValueError) as raised:
                _commit_result(output, {"a": 1}, (info.st_dev, info.st_ino, digest))
            self.assertIn("changed", str(raised.exception))
            self.assertEqual(output.read_text(encoding="utf-8"), "replaced")
            self.assertEqual([path.name for path in root.iterdir()], ["score.json"])

    def test_cli_output_must_differ_from_inputs(self) -> None:
        rubric = self.write_rubric(freeze_rubric(rubric_document(criterion("c1"))))
        code, output = run_cli(
            "score", "--rubric", str(rubric), "--trace", str(self.trace), "--output", str(self.trace)
        )
        self.assertEqual(code, 2)
        self.assertIn("--output must differ", output)
        code, output = run_cli("score", "--rubric", str(rubric), "--trace", str(self.trace), "--output", str(rubric))
        self.assertEqual(code, 2)
        self.assertIn("--output must differ", output)

    def test_cli_rejects_unfrozen_or_tampered_rubric(self) -> None:
        draft = self.write_rubric(rubric_document(criterion("c1")), "draft.json")
        code, output = run_cli("score", "--rubric", str(draft), "--trace", str(self.trace))
        self.assertEqual(code, 2)
        self.assertIn("not frozen", output)
        frozen_doc = freeze_rubric(rubric_document(criterion("c1")))
        frozen_doc["criteria"][0]["title"] = "改过的标题"
        tampered = self.write_rubric(frozen_doc, "tampered.json")
        code, output = run_cli("score", "--rubric", str(tampered), "--trace", str(self.trace))
        self.assertEqual(code, 2)
        self.assertIn("hash", output)

    def test_cli_judge_flag_errors(self) -> None:
        rubric = self.write_rubric(freeze_rubric(rubric_document(criterion("c1"))))
        code, output = run_cli("score", "--rubric", str(rubric), "--trace", str(self.trace), "--judge-version", "v1")
        self.assertEqual(code, 2)
        self.assertIn("require --judge-cmd", output)
        code, output = run_cli(
            "score",
            "--rubric",
            str(rubric),
            "--trace",
            str(self.trace),
            "--judge-cmd",
            sys.executable,
            "--judge-timeout",
            "not-a-number",
        )
        self.assertEqual(code, 2)
        self.assertIn("--judge-timeout must be a number", output)
        self.assertNotIn("not-a-number", output)
        code, output = run_cli("score", "--rubric", str(rubric), "--trace", str(self.trace), "--judge-cmd", "   ")
        self.assertEqual(code, 2)

    def test_cli_with_subprocess_judge_and_cache(self) -> None:
        document = rubric_document(criterion("c1", conditions=leaf("llm_judge", "history", prompt="是否记录了咳嗽")))
        rubric = self.write_rubric(freeze_rubric(document))
        script = (
            "import json, sys\n"
            "request = json.load(sys.stdin)\n"
            "met = '咳嗽' in request['text']\n"
            "quote = '咳嗽' if met else ''\n"
            "print(json.dumps({'met': met, 'quote': quote}, ensure_ascii=False))\n"
        )
        command = shlex.join([sys.executable, "-c", script])
        cache_dir = self.root / "cache"
        args = [
            "score",
            "--rubric",
            str(rubric),
            "--trace",
            str(self.trace),
            "--judge-cmd",
            command,
            "--judge-version",
            "fake-v1",
            "--judge-cache",
            str(cache_dir),
        ]
        code, output = run_cli(*args)
        self.assertEqual(code, 0, output)
        result = load_json(self.trace.with_suffix(".score.json"))
        check_score_result(result)
        self.assertTrue(result["criteria"][0]["met"])
        self.assertEqual(result["judgeVersion"], "fake-v1")
        self.assertFalse(result["criteria"][0]["evidence"][0]["cached"])
        code, output = run_cli(*args)
        self.assertEqual(code, 0, output)
        result = load_json(self.trace.with_suffix(".score.json"))
        self.assertTrue(result["criteria"][0]["evidence"][0]["cached"])
        code, output = run_cli(
            "score",
            "--rubric",
            str(rubric),
            "--trace",
            str(self.trace),
            "--judge-cmd",
            command,
            "--output",
            str(self.root / "no-version.json"),
        )
        self.assertEqual(code, 0, output)
        result = load_json(self.root / "no-version.json")
        self.assertTrue(result["judgeVersion"].startswith("cmd-"))

    def test_cli_unreadable_trace_is_tool_error(self) -> None:
        rubric = self.write_rubric(freeze_rubric(rubric_document(criterion("c1"))))
        broken = self.root / "broken.jsonl"
        broken.write_text('{"tool": \n', encoding="utf-8")
        code, output = run_cli("score", "--rubric", str(rubric), "--trace", str(broken))
        self.assertEqual(code, 2)
        self.assertIn("ValueError", output)


class R3EvidenceAndPreconditionTests(unittest.TestCase):
    def test_regex_and_judge_evidence_do_not_leak_credentials(self) -> None:
        token = "synthetic" + "TokenXY"
        snapshot = complete(history="认证" + "Bearer " + token)
        regex_rubric = make_rubric(criterion("c1", conditions=leaf("field_regex", "history", pattern=token)))
        regex_result = score_events(regex_rubric, trace_with(snapshot))
        item = regex_result["criteria"][0]["evidence"][0]
        self.assertTrue(item["met"])
        self.assertEqual(item["match"], "[TOKEN]")
        self.assertNotIn("pattern", item)
        self.assertNotIn(token, json.dumps(regex_result, ensure_ascii=False))
        check_score_result(regex_result)

        quote_rubric = make_rubric(criterion("c1", conditions=leaf("evidence_quote", "history", quote=token)))
        quote_result = score_events(quote_rubric, trace_with(snapshot))
        self.assertEqual(quote_result["criteria"][0]["evidence"][0]["quote"], "[TOKEN]")
        self.assertNotIn(token, json.dumps(quote_result, ensure_ascii=False))

        judge_rubric = make_rubric(criterion("c1", conditions=leaf("llm_judge", "history", prompt="判断")))
        judge = FakeJudge({"met": True, "quote": token})
        judge_result = score_events(judge_rubric, trace_with(snapshot), judge=judge)
        self.assertEqual(judge_result["criteria"][0]["evidence"][0]["quote"], "[TOKEN]")
        self.assertNotIn(token, json.dumps(judge_result, ensure_ascii=False))
        check_score_result(judge_result)

    def test_non_ascii_prefix_before_bearer_is_masked_in_evidence(self) -> None:
        token = "synthetic" + "TokenXY"
        snapshot = complete(history="病历：" + "Bearer " + token)
        rubric = make_rubric(criterion("c1", conditions=leaf("field_regex", "history", pattern=r"(?<=Bearer )\S+")))
        result = score_events(rubric, trace_with(snapshot))
        self.assertEqual(result["criteria"][0]["evidence"][0]["match"], "[TOKEN]")
        self.assertNotIn(token, json.dumps(result, ensure_ascii=False))

    def test_illegal_authoritative_status_is_rejected(self) -> None:
        rubric = make_rubric(
            criterion(
                "c1",
                clinicalImpact=3,
                taskCentrality=3,
                conditions=leaf("action_absent", "tests_ordered"),
            )
        )
        for status in ("success ", "done", "", None):
            with self.subTest(status=status):
                event = envelope("tests_ordered", action="o-1", status=status, input={"names": ["x"]})
                if status is None:
                    event.pop("status")
                with self.assertRaises(ValueError):
                    score_events(rubric, [event, *trace_with(complete())])
        agent_event = envelope("tests_ordered", action="o-1", status="done", source="agent")
        result = score_events(rubric, [agent_event, *trace_with(complete())])
        self.assertEqual(result["status"], "graded")

    def test_illegal_authoritative_run_id_is_rejected(self) -> None:
        rubric = make_rubric(criterion("c1", conditions=leaf("action_exists", "chart_read")))
        for raw in (123, "", "   ", ["run-test"]):
            with self.subTest(raw=raw):
                event = envelope("chart_read", action="c-1", runId=raw)
                with self.assertRaises(ValueError):
                    score_events(rubric, [event, *trace_with(complete())])


class R3EvidenceTruncationTests(unittest.TestCase):
    def setUp(self) -> None:
        false_leaves = [leaf("field_equals", "allergy", value=f"wrong-{index}") for index in range(50)]
        self.false_block = group("or", *false_leaves)

    def test_or_keeps_the_deciding_true_evidence(self) -> None:
        rubric = make_rubric(
            criterion(
                "c1",
                conditions=group("or", self.false_block, leaf("field_equals", "allergy", value="否认药物过敏史")),
            )
        )
        result = score_events(rubric, trace_with(complete()))
        entry = result["criteria"][0]
        self.assertTrue(entry["met"])
        self.assertEqual(len(entry["evidence"]), 50)
        self.assertTrue(entry.get("evidenceTruncated"))
        self.assertTrue(any(item["met"] is True for item in entry["evidence"]))
        check_score_result(result)
        compare_documents(result, result)

    def test_and_keeps_the_deciding_false_evidence(self) -> None:
        true_leaves = [leaf("field_equals", "allergy", value="否认药物过敏史") for _ in range(50)]
        rubric = make_rubric(
            criterion(
                "c1",
                conditions=group("and", group("and", *true_leaves), leaf("field_equals", "allergy", value="other")),
            )
        )
        result = score_events(rubric, trace_with(complete()))
        entry = result["criteria"][0]
        self.assertFalse(entry["met"])
        self.assertEqual(len(entry["evidence"]), 50)
        self.assertTrue(any(item["met"] is False for item in entry["evidence"]))
        check_score_result(result)

    def test_unknown_deciding_evidence_survives_truncation(self) -> None:
        soft_rubric = make_rubric(
            criterion(
                "c1",
                conditions=group("or", self.false_block, leaf("llm_judge", "allergy", prompt="判断是否记录过敏史")),
            )
        )
        soft = score_events(soft_rubric, trace_with(complete()))
        entry = soft["criteria"][0]
        self.assertIsNone(entry["met"])
        self.assertTrue(entry["possible"])
        self.assertTrue(any(item.get("errorCode") == "judge_disabled" for item in entry["evidence"]))
        check_score_result(soft)

        hard_rubric = make_rubric(
            criterion(
                "c1",
                conditions=group("or", self.false_block, leaf("llm_judge", "history", prompt="判断是否记录咳嗽")),
            )
        )
        hard = score_events(hard_rubric, trace_with(complete(history="x" * 100_001)))
        entry = hard["criteria"][0]
        self.assertIsNone(entry["met"])
        self.assertFalse(entry["possible"])
        self.assertTrue(any(item.get("errorCode") == "target_text_too_long" for item in entry["evidence"]))
        check_score_result(hard)


class R3JudgeIsolationTests(unittest.TestCase):
    def test_broken_version_property_is_isolated(self) -> None:
        class BrokenVersionJudge:
            @property
            def version(self) -> str:
                raise RuntimeError("private message")

            def judge(self, request: dict) -> object:
                raise AssertionError("judge must not be called without a version")

        rubric = make_rubric(criterion("c1", conditions=leaf("llm_judge", "history", prompt="判断")))
        result = score_events(rubric, trace_with(complete()), judge=BrokenVersionJudge())
        self.assertEqual(result["reason"], "judge_unavailable")
        self.assertEqual(result["criteria"][0]["evidence"][0]["errorCode"], "judge_failed")
        self.assertNotIn("private message", json.dumps(result, ensure_ascii=False))
        check_score_result(result)

        empty_rubric = make_rubric(criterion("c1", conditions=leaf("llm_judge", "allergy", prompt="判断")))
        empty = score_events(empty_rubric, trace_with(complete(allergy="")), judge=BrokenVersionJudge())
        self.assertEqual(empty["status"], "graded")
        self.assertEqual(empty["criteria"][0]["evidence"][0]["errorCode"], "target_text_empty")
        self.assertNotIn("private message", json.dumps(empty, ensure_ascii=False))
        check_score_result(empty)

    def test_dynamic_version_is_read_once(self) -> None:
        class CountingJudge:
            def __init__(self) -> None:
                self.accesses = 0

            @property
            def version(self) -> str:
                self.accesses += 1
                return f"v{self.accesses}"

            def judge(self, request: dict) -> object:
                return {"met": True, "quote": "咳嗽"}

        judge = CountingJudge()
        rubric = make_rubric(criterion("c1", conditions=leaf("llm_judge", "history", prompt="判断")))
        result = score_events(rubric, trace_with(complete()), judge=judge)
        self.assertEqual(judge.accesses, 1)
        self.assertEqual(result["judgeVersion"], "v1")
        self.assertEqual(result["criteria"][0]["evidence"][0]["judgeVersion"], "v1")
        check_score_result(result)

    def test_missing_judge_version_is_a_tool_error(self) -> None:
        class NoVersionJudge:
            def judge(self, request: dict) -> object:
                return {"met": True, "quote": "咳嗽"}

        rubric = make_rubric(criterion("c1", conditions=leaf("llm_judge", "history", prompt="判断")))
        with self.assertRaises(ValueError):
            score_events(rubric, trace_with(complete()), judge=NoVersionJudge())
        with self.assertRaises(ValueError):
            score_events(rubric, trace_with(complete()), judge=object())


class R3JudgeProcessAndCacheTests(unittest.TestCase):
    def test_unsafe_cache_entries_are_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "cache"
            cache = JudgeCache(directory)
            key = "e" * 64
            cache.put(key, {"met": False, "quote": ""}, "咳嗽两天")
            path = directory / f"{key}.json"
            self.assertEqual(cache.get(key, "咳嗽两天"), {"met": False, "quote": ""})
            os.chmod(path, 0o666)
            self.assertIsNone(cache.get(key, "咳嗽两天"))
            os.chmod(path, 0o600)
            self.assertEqual(cache.get(key, "咳嗽两天"), {"met": False, "quote": ""})
            link = Path(tmp) / "linked.json"
            os.link(path, link)
            self.assertIsNone(cache.get(key, "咳嗽两天"))
            link.unlink()
            fd = os.open(path, os.O_RDONLY)
            real_uid = os.geteuid()
            with mock.patch.object(judge_module.os, "geteuid", return_value=real_uid + 1):
                self.assertIsNone(judge_module._read_fd(fd))
            self.assertEqual(cache.get(key, "咳嗽两天"), {"met": False, "quote": ""})

    def test_unsafe_cache_entry_does_not_skip_the_judge(self) -> None:
        rubric = make_rubric(criterion("c1", conditions=leaf("llm_judge", "history", prompt="判断")))
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "cache"
            cache = JudgeCache(directory)
            judge = FakeJudge({"met": True, "quote": "咳嗽"})
            events = trace_with(complete(history="咳嗽两天"))
            score_events(rubric, events, judge=judge, cache=cache)
            self.assertEqual(judge.calls, 1)
            path = next(directory.iterdir())
            os.chmod(path, 0o666)
            with self.assertRaisesRegex(ValueError, "not safe"):
                score_events(rubric, events, judge=judge, cache=cache)
            self.assertEqual(judge.calls, 2)

    def test_reader_failure_is_not_accepted(self) -> None:
        class FakeStream:
            def __init__(self) -> None:
                self.calls = 0
                self.closed = False

            def read1(self, size: int) -> bytes:
                self.calls += 1
                if self.calls == 1:
                    return b'{"met": false, "quote": ""}'
                raise OSError("pipe read failed")

            def close(self) -> None:
                self.closed = True

        class FakeProcess:
            def __init__(self) -> None:
                self.stdout = FakeStream()
                self.stdin = io.BytesIO()
                self.returncode = 0
                self.killed = False

            def wait(self, timeout: float | None = None) -> int:
                return 0

            def kill(self) -> None:
                self.killed = True

        judge = SubprocessJudge([sys.executable, "-c", "pass"], "fake-v1", timeout=5)
        with self.assertRaises(JudgeError) as raised:
            judge._communicate_threads(FakeProcess(), b'{"text": "x"}')
        self.assertIn("could not be read", str(raised.exception))

    @unittest.skipUnless(os.name == "posix", "POSIX non-blocking pipes")
    def test_inherited_stdout_does_not_block_or_leak_threads(self) -> None:
        script = (
            "import json, subprocess, sys\n"
            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(0.8)'])\n"
            "print(json.dumps({'met': False, 'quote': ''}))\n"
            "sys.stdout.flush()\n"
        )
        judge = SubprocessJudge([sys.executable, "-c", script], "fake-v1", timeout=5)
        before = threading.active_count()
        started = time.monotonic()
        with self.assertRaises(JudgeError) as raised:
            judge.judge({"text": "咳嗽两天"})
        elapsed = time.monotonic() - started
        self.assertIn("did not close", str(raised.exception))
        self.assertLess(elapsed, 1.5)
        self.assertEqual(threading.active_count(), before)

    def test_commit_refuses_same_inode_content_change(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output = root / "score.json"
            output.write_text('{"a": 1}\n', encoding="utf-8")
            info = os.lstat(output)
            digest = hashlib.sha256(output.read_bytes()).hexdigest()
            identity = (info.st_dev, info.st_ino, digest)
            output.write_text('{"a": 2}\n', encoding="utf-8")
            self.assertEqual(os.lstat(output).st_ino, info.st_ino)
            with self.assertRaises(ValueError) as raised:
                _commit_result(output, {"a": 3}, identity)
            self.assertIn("changed", str(raised.exception))
            self.assertEqual(output.read_text(encoding="utf-8"), '{"a": 2}\n')
            self.assertEqual([path.name for path in root.iterdir()], ["score.json"])


class R3ScoreCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.events = trace_with(complete(history="咳嗽两天"))
        self.trace = self.root / "trace.jsonl"
        write_jsonl(self.trace, self.events)
        self.rubric = self.root / "rubric.json"
        dump_json(self.rubric, freeze_rubric(rubric_document(criterion("c1"))))

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_cli_masks_output_path(self) -> None:
        output = self.root / "result.json"
        code, printed = run_cli(
            "score", "--rubric", str(self.rubric), "--trace", str(self.trace), "--output", str(output)
        )
        self.assertEqual(code, 0, printed)
        summary = json.loads(printed)
        self.assertEqual(summary["output"], "[PATH]")
        self.assertNotIn(str(output), printed)

    def test_cli_keeps_relative_output_path(self) -> None:
        original = os.getcwd()
        os.chdir(self.root)
        try:
            code, printed = run_cli(
                "score", "--rubric", str(self.rubric), "--trace", str(self.trace), "--output", "result.json"
            )
        finally:
            os.chdir(original)
        self.assertEqual(code, 0, printed)
        self.assertEqual(json.loads(printed)["output"], "result.json")
        self.assertTrue((self.root / "result.json").is_file())

    def test_lone_surrogate_identifiers_round_trip(self) -> None:
        events = trace_with(complete())
        events[0]["actionId"] = LONE_SURROGATE
        events[0]["runId"] = LONE_SURROGATE
        events[1]["runId"] = LONE_SURROGATE
        rubric = make_rubric(criterion("c1"))
        result = score_events(rubric, events)
        check_score_result(result)
        self.assertEqual(result["runId"], "\ufffd")
        self.assertEqual(result["snapshotRef"]["actionId"], "\ufffd")
        json.dumps(result, ensure_ascii=False).encode("utf-8")
        output = self.root / "result.json"
        _commit_result(output, result, None)
        stored = load_json(output)
        check_score_result(stored)
        self.assertNotIn(LONE_SURROGATE, output.read_text(encoding="utf-8"))


class R3EvidenceShapeTests(unittest.TestCase):
    def test_decided_and_undecided_evidence_shapes_are_strict(self) -> None:
        rubric = make_rubric(criterion("c1", conditions=leaf("llm_judge", "history", prompt="判断")))
        judge = FakeJudge({"met": True, "quote": "咳嗽"})
        result = score_events(rubric, trace_with(complete(history="咳嗽两天")), judge=judge)
        broken = json.loads(json.dumps(result))
        broken["criteria"][0]["evidence"][0]["errorCode"] = "judge_disabled"
        with self.assertRaisesRegex(ValueError, "decided judge verdict"):
            check_score_result(broken)

        list_rubric = make_rubric(
            criterion("c1", conditions=leaf("list_includes", "diagnosis", match={"name": "dx-alpha"}))
        )
        list_result = score_events(
            list_rubric, trace_with(complete(diagnosis=[{"name": "dx-alpha", "certainty": "confirmed"}]))
        )
        broken = json.loads(json.dumps(list_result))
        del broken["criteria"][0]["evidence"][0]["index"]
        with self.assertRaisesRegex(ValueError, "list_includes"):
            check_score_result(broken)

        regex_rubric = make_rubric(criterion("c1", conditions=leaf("field_regex", "history", pattern="咳嗽")))
        regex_result = score_events(regex_rubric, trace_with(complete(history="咳嗽两天")))
        broken = json.loads(json.dumps(regex_result))
        del broken["criteria"][0]["evidence"][0]["match"]
        with self.assertRaisesRegex(ValueError, "field_regex"):
            check_score_result(broken)


class R4EvidenceAndJudgeTests(unittest.TestCase):
    def test_nested_or_truncation_keeps_the_deciding_true_evidence(self) -> None:
        false_block = group("or", *[leaf("field_equals", "allergy", value=f"n-{i}") for i in range(48)])
        conditions = group(
            "or",
            group(
                "and",
                leaf("field_equals", "allergy", value="否认药物过敏史"),
                leaf("field_equals", "allergy", value="wrong"),
            ),
            false_block,
            leaf("field_contains", "history", text="咳嗽"),
        )
        rubric = make_rubric(criterion("c1", conditions=conditions))
        result = score_events(rubric, trace_with(complete(history="两天前开始咳嗽")))
        entry = result["criteria"][0]
        self.assertTrue(entry["met"])
        self.assertEqual(len(entry["evidence"]), 50)
        self.assertTrue(entry.get("evidenceTruncated"))
        self.assertEqual(entry["evidence"][-1]["kind"], "field_contains")
        self.assertEqual(entry["evidence"][-1]["target"], "history")
        self.assertIs(entry["evidence"][-1]["met"], True)
        check_score_result(result)
        compare_documents(result, result)

    def test_nested_and_ignores_soft_unknown_inside_failed_subtree(self) -> None:
        false_leaves = [leaf("field_equals", "allergy", value=f"n-{i}") for i in range(49)]
        conditions = group(
            "and",
            group("or", leaf("llm_judge", "history", prompt="判断"), *false_leaves),
            leaf("field_contains", "history", text="不存在"),
        )
        rubric = make_rubric(criterion("c1", conditions=conditions))
        result = score_events(rubric, trace_with(complete(history="两天前开始咳嗽")))
        entry = result["criteria"][0]
        self.assertFalse(entry["met"])
        self.assertEqual(len(entry["evidence"]), 50)
        self.assertEqual(entry["evidence"][-1]["kind"], "field_contains")
        self.assertIs(entry["evidence"][-1]["met"], False)
        check_score_result(result)

    def test_deterministic_evidence_content_is_checked(self) -> None:
        cases: list[tuple[str, dict, dict, str]] = []

        equals_rubric = make_rubric(criterion("c1"))
        equals_result = score_events(equals_rubric, trace_with(complete()))
        cases.append(("field_equals", equals_rubric, equals_result, "expected == actual"))

        regex_rubric = make_rubric(criterion("c1", conditions=leaf("field_regex", "history", pattern="咳嗽")))
        regex_result = score_events(regex_rubric, trace_with(complete(history="咳嗽两天")))
        cases.append(("field_regex", regex_rubric, regex_result, "field_regex"))

        contains_rubric = make_rubric(criterion("c1", conditions=leaf("field_contains", "history", text="咳嗽")))
        contains_result = score_events(contains_rubric, trace_with(complete(history="咳嗽两天")))
        cases.append(("field_contains", contains_rubric, contains_result, "field_contains"))

        list_rubric = make_rubric(
            criterion("c1", conditions=leaf("list_includes", "diagnosis", match={"name": "dx-alpha"}))
        )
        list_result = score_events(
            list_rubric, trace_with(complete(diagnosis=[{"name": "dx-alpha", "certainty": "confirmed"}]))
        )
        cases.append(("list_includes", list_rubric, list_result, "unknown field"))

        quote_rubric = make_rubric(criterion("c1", conditions=leaf("evidence_quote", "history", quote="咳嗽")))
        quote_result = score_events(quote_rubric, trace_with(complete(history="咳嗽两天")))
        cases.append(("evidence_quote", quote_rubric, quote_result, "evidence_quote"))

        for kind, _rubric, result, _message in cases:
            with self.subTest(kind=kind):
                broken = json.loads(json.dumps(result))
                item = broken["criteria"][0]["evidence"][0]
                if kind == "field_equals":
                    item["expected"] = "不同的值"
                elif kind == "field_regex":
                    item["match"] = None
                elif kind == "field_contains":
                    item["text"] = ""
                elif kind == "list_includes":
                    item["match"] = {"hello": []}
                else:
                    item["quote"] = ""
                with self.assertRaisesRegex(ValueError, _message):
                    check_score_result(broken)

        broken = json.loads(json.dumps(contains_result))
        broken["criteria"][0]["evidence"][0]["target"] = "run_completed"
        with self.assertRaisesRegex(ValueError, "chart text field"):
            check_score_result(broken)
        broken = json.loads(json.dumps(regex_result))
        broken["criteria"][0]["evidence"][0]["pattern"] = "咳嗽"
        with self.assertRaisesRegex(ValueError, "field_regex"):
            check_score_result(broken)

    def test_llm_judge_evidence_version_and_fields_are_consistent(self) -> None:
        rubric = make_rubric(criterion("c1", conditions=leaf("llm_judge", "history", prompt="判断")))
        judge = FakeJudge({"met": True, "quote": "咳嗽"})
        result = score_events(rubric, trace_with(complete(history="咳嗽两天")), judge=judge)
        broken = json.loads(json.dumps(result))
        broken["judgeVersion"] = None
        with self.assertRaisesRegex(ValueError, "does not match the result"):
            check_score_result(broken)
        broken = json.loads(json.dumps(result))
        broken["criteria"][0]["evidence"][0]["errorCode"] = "judge_disabled"
        broken["criteria"][0]["evidence"][0]["judgeVersion"] = "j2"
        broken["criteria"][0]["evidence"][0]["cached"] = True
        broken["criteria"][0]["evidence"][0]["quote"] = "咳嗽"
        with self.assertRaises(ValueError):
            check_score_result(broken)
        disabled_rubric = make_rubric(criterion("c1", conditions=leaf("llm_judge", "history", prompt="判断")))
        disabled = score_events(disabled_rubric, trace_with(complete(history="咳嗽两天")))
        broken = json.loads(json.dumps(disabled))
        broken["criteria"][0]["evidence"][0]["judgeVersion"] = "j2"
        with self.assertRaises(ValueError):
            check_score_result(broken)
        broken = json.loads(json.dumps(disabled))
        broken["criteria"][0]["evidence"][0]["error"] = "not fixed"
        with self.assertRaisesRegex(ValueError, "fixed text"):
            check_score_result(broken)

    def test_attribute_error_from_version_property_is_isolated(self) -> None:
        class BrokenJudge:
            @property
            def version(self) -> str:
                raise AttributeError("internal dependency missing")

            def judge(self, request: dict) -> object:
                raise AssertionError("must not be called")

        rubric = make_rubric(criterion("c1", conditions=leaf("llm_judge", "history", prompt="判断")))
        result = score_events(rubric, trace_with(complete(history="咳嗽两天")), judge=BrokenJudge())
        self.assertEqual(result["reason"], "judge_unavailable")
        self.assertEqual(result["criteria"][0]["evidence"][0]["errorCode"], "judge_failed")
        self.assertNotIn("internal dependency missing", json.dumps(result))
        check_score_result(result)

    def test_deadline_is_not_extended_after_io_completes(self) -> None:
        class FakeKey:
            def __init__(self, data: str) -> None:
                self.data = data

        class FakeSelector:
            def __init__(self) -> None:
                self.calls = 0

            def register(self, fd: int, events: int, data: str) -> None:
                pass

            def select(self, timeout: float) -> list[tuple[FakeKey, None]]:
                self.calls += 1
                if self.calls == 1:
                    return [(FakeKey("read"), None), (FakeKey("write"), None)]
                return [(FakeKey("read"), None)]

            def unregister(self, fd: int) -> None:
                pass

            def close(self) -> None:
                pass

        class FakeStream:
            def __init__(self, fd: int) -> None:
                self.fd = fd
                self.closed = False

            def fileno(self) -> int:
                return self.fd

            def close(self) -> None:
                self.closed = True

        class FakeProcess:
            def __init__(self) -> None:
                self.stdout = FakeStream(10)
                self.stdin = FakeStream(11)
                self.returncode: int | None = None
                self.killed = False
                self.wait_timeouts: list[float | None] = []

            def poll(self) -> int | None:
                return self.returncode

            def kill(self) -> None:
                self.killed = True

            def wait(self, timeout: float | None = None) -> int:
                self.wait_timeouts.append(timeout)
                if self.returncode is None:
                    self.returncode = -9
                return self.returncode

        process = FakeProcess()
        judge = SubprocessJudge([sys.executable, "-c", "pass"], "fake-v1", timeout=0.01)
        clock = iter([0.0, 0.0, 0.005, 0.011])
        with (
            mock.patch.object(judge_module.os, "set_blocking"),
            mock.patch.object(judge_module.os, "read", side_effect=[b'{"met": false, "quote": ""}', b""]),
            mock.patch.object(judge_module.os, "write", return_value=10_000),
            mock.patch("selectors.DefaultSelector", FakeSelector),
            mock.patch.object(judge_module.time, "monotonic", side_effect=lambda: next(clock)),
        ):
            with self.assertRaisesRegex(JudgeError, "timed out"):
                judge._communicate_posix(process, b"payload")
        self.assertTrue(process.killed)
        self.assertEqual(process.wait_timeouts, [0])

    def test_selector_setup_failures_kill_and_close_the_process(self) -> None:
        def attempt(failure: str) -> list[subprocess.Popen[bytes]]:
            real_popen = judge_module.subprocess.Popen
            started: list[subprocess.Popen[bytes]] = []

            def fake_popen(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
                process = real_popen(*args, **kwargs)  # type: ignore[arg-type]
                started.append(process)
                return process

            class BadSelector:
                def register(self, *args: object) -> None:
                    raise OSError("register failed")

                def close(self) -> None:
                    pass

            if failure == "selector":
                selector_patch = mock.patch("selectors.DefaultSelector", side_effect=OSError("no selector"))
            else:
                selector_patch = mock.patch("selectors.DefaultSelector", BadSelector)
            judge = SubprocessJudge([sys.executable, "-c", "import time; time.sleep(5)"], "v1", timeout=5)
            with mock.patch.object(judge_module.subprocess, "Popen", fake_popen), selector_patch:
                with self.assertRaises(JudgeError):
                    judge.judge({"text": "咳嗽两天"})
            return started

        for failure in ("selector", "register"):
            with self.subTest(failure=failure):
                started = attempt(failure)
                self.assertEqual(len(started), 1)
                process = started[0]
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    self.fail("judge process was not terminated")
                self.assertIsNotNone(process.poll())
                self.assertTrue(process.stdout.closed if process.stdout else False)
                self.assertTrue(process.stdin.closed if process.stdin else False)


class R4CacheAndOutputTests(unittest.TestCase):
    def test_cache_write_refuses_unsafe_existing_entry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "cache"
            cache = JudgeCache(directory)
            key = "f" * 64
            cache.put(key, {"met": False, "quote": ""}, "咳嗽两天")
            path = directory / f"{key}.json"
            original = path.read_bytes()
            os.chmod(path, 0o666)
            with self.assertRaisesRegex(ValueError, "not safe"):
                cache.put(key, {"met": True, "quote": "咳嗽"}, "咳嗽两天")
            self.assertEqual(path.read_bytes(), original)
            os.chmod(path, 0o600)
            link = Path(tmp) / "linked.json"
            os.link(path, link)
            with self.assertRaisesRegex(ValueError, "not safe"):
                cache.put(key, {"met": True, "quote": "咳嗽"}, "咳嗽两天")
            link.unlink()
            info = os.stat(path)
            with mock.patch.object(judge_module.os, "geteuid", return_value=os.geteuid() + 1):
                self.assertFalse(judge_module._entry_stat_is_safe(info))
            self.assertTrue(judge_module._entry_stat_is_safe(info))
            os.chmod(path, 0o644)
            self.assertTrue(judge_module._entry_stat_is_safe(info))

    def test_directory_creation_race_never_chmods_a_symlink_target(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            victim = root / "victim"
            victim.mkdir()
            os.chmod(victim, 0o755)
            directory = root / "cache"
            cache = JudgeCache(directory)

            def fake_makedirs(path: object, mode: int = 0o777, exist_ok: bool = False) -> None:
                os.symlink(victim, Path(str(path)))

            with mock.patch.object(judge_module.os, "makedirs", fake_makedirs):
                with self.assertRaises(ValueError):
                    cache.put("a" * 64, {"met": False, "quote": ""}, "咳嗽两天")
            self.assertEqual(stat.S_IMODE(victim.stat().st_mode), 0o755)
            self.assertTrue(directory.is_symlink())

    def test_cli_refuses_to_overwrite_result_appearing_during_scoring(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rubric = root / "rubric.json"
            trace = root / "trace.jsonl"
            output = root / "score.json"
            dump_json(rubric, freeze_rubric(rubric_document(criterion("c1"))))
            write_jsonl(trace, trace_with(complete()))
            original = score_module.score_events

            def competing(*args: object, **kwargs: object) -> dict:
                result = original(*args, **kwargs)
                dump_json(output, result)
                return result  # type: ignore[return-value]

            with mock.patch.object(score_module, "score_events", side_effect=competing):
                code, printed = run_cli(
                    "score", "--rubric", str(rubric), "--trace", str(trace), "--output", str(output)
                )
            self.assertEqual(code, 2, printed)
            self.assertIn("changed while scoring", printed)
            self.assertTrue(output.is_file())
            check_score_result(load_json(output))


class R5EvidenceTruncationTests(unittest.TestCase):
    def test_truncation_keeps_the_first_evaluated_condition(self) -> None:
        judges = [leaf("llm_judge", "history", prompt="判断") for _ in range(51)]
        conditions = group(
            "and",
            leaf("field_equals", "allergy", value="否认药物过敏史"),
            group("and", *judges[:50]),
            group("and", *judges[50:]),
        )
        rubric = make_rubric(criterion("c1", conditions=conditions))
        truncated = score_events(rubric, trace_with(complete(history="两天前开始咳嗽")))
        entry = truncated["criteria"][0]
        self.assertIsNone(entry["met"])
        self.assertTrue(entry["possible"])
        self.assertTrue(entry.get("evidenceTruncated"))
        self.assertEqual(len(entry["evidence"]), 50)
        self.assertEqual(entry["evidence"][0]["kind"], "field_equals")
        self.assertEqual(entry["evidence"][0]["target"], "allergy")
        self.assertTrue(any(item.get("errorCode") == "judge_disabled" for item in entry["evidence"]))
        check_score_result(truncated)

        judge = FakeJudge({"met": False, "quote": ""})
        decided = score_events(rubric, trace_with(complete(history="两天前开始咳嗽")), judge=judge)
        check_score_result(decided)
        kind, _, comparable, _ = compare_documents(truncated, decided)
        self.assertEqual((kind, comparable), ("score", True))


if __name__ == "__main__":
    unittest.main()
