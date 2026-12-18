from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from clinic_eval import lint_rubric as lint_module
from clinic_eval.casefile import parse_case
from clinic_eval.clinic import Session
from clinic_eval.common import dump_json, load_json, write_jsonl
from clinic_eval.lint_rubric import lint_document
from clinic_eval.rubric import load_rubric, parse_rubric
from helpers import (
    EMAIL_LIKE,
    case_document,
    chart,
    complete,
    criterion,
    envelope,
    freeze_rubric,
    group,
    leaf,
    make_case,
    rubric_document,
    run_cli,
    tests_ordered,
)


def ref_trace(snapshot: dict | None = None, *before: dict, submitted: bool = True) -> list[dict]:
    events = [
        envelope("run_started", case_id=None, action="run-0", input={"caseIds": ["case-1"]}),
        envelope("question_asked", action="q-1", input={"question": "哪里不舒服？"}, output={"reply": "咳嗽"}),
    ]
    events += list(before)
    events.append(envelope("chart_snapshot", action="snap-1", output=snapshot if snapshot is not None else complete()))
    if submitted:
        events.append(
            envelope("case_submitted", action="sub-1", output={"timeBudgetExhausted": False, "remainingSeconds": 50})
        )
    return events


def codes(report: dict, key: str = "problems") -> list[str]:
    return [entry["code"] for entry in report[key]]


class StructureLintTests(unittest.TestCase):
    def test_clean_draft_passes(self) -> None:
        document = rubric_document()
        report = lint_document(document)
        self.assertTrue(report["ok"])
        self.assertEqual(report["problems"], [])
        self.assertEqual(report["warnings"], [])
        self.assertEqual(report["rubricId"], "rubric-demo")
        self.assertEqual(report["caseId"], "case-1")
        self.assertEqual(report["version"], 1)
        self.assertEqual(report["hash"], parse_rubric(document).hash)
        self.assertFalse(report["frozen"])
        self.assertIsNone(report["storedHash"])
        self.assertEqual(report["criteriaCount"], 1)

    def test_invalid_rubric_becomes_a_problem(self) -> None:
        for document in ([], {"criteria": []}, rubric_document(criteria=[]), rubric_document(version=0)):
            report = lint_document(document)
            self.assertFalse(report["ok"])
            self.assertEqual(codes(report), ["invalid_rubric"])
            self.assertEqual(report["criteriaCount"], 0)
            self.assertIsNone(report["hash"])

    def test_zero_weight_criterion_is_invalid(self) -> None:
        document = rubric_document(
            criterion("c-zero", clinicalImpact=0, taskCentrality=0),
            criterion("c1"),
        )
        report = lint_document(document)
        self.assertFalse(report["ok"])
        self.assertEqual(codes(report), ["invalid_rubric"])

    def test_private_content_in_report_is_masked(self) -> None:
        report = lint_document(rubric_document(criterion("c1", title=EMAIL_LIKE)))
        self.assertFalse(report["ok"])
        rendered = str(report)
        self.assertNotIn(EMAIL_LIKE, rendered)

    def test_hash_mismatch_is_a_problem(self) -> None:
        frozen = freeze_rubric(rubric_document())
        tampered = {**frozen, "criteria": [criterion("c1", title="改过的标题")]}
        report = lint_document(tampered)
        self.assertFalse(report["ok"])
        self.assertEqual(codes(report), ["hash_mismatch"])
        self.assertEqual(report["storedHash"], frozen["hash"])
        self.assertNotEqual(report["hash"], frozen["hash"])
        self.assertTrue(report["frozen"])

    def test_frozen_without_hash_is_invalid(self) -> None:
        report = lint_document({**rubric_document(), "frozen": True})
        self.assertFalse(report["ok"])
        self.assertEqual(codes(report), ["invalid_rubric"])


class CaseLintTests(unittest.TestCase):
    def test_case_must_match_case_id_and_rubric_ref(self) -> None:
        case = make_case(rubricRef="rubric-demo")
        clean = rubric_document(caseId="case-demo")
        report = lint_document(clean, case=case)
        self.assertTrue(report["ok"], report)
        wrong_id = rubric_document(caseId="case-other")
        report = lint_document(wrong_id, case=case)
        self.assertIn("case_mismatch", codes(report))
        wrong_ref = rubric_document(caseId="case-demo", rubricId="rubric-other")
        report = lint_document(wrong_ref, case=case)
        self.assertIn("case_reference_mismatch", codes(report))
        case_without_ref = make_case()
        report = lint_document(clean, case=case_without_ref)
        self.assertTrue(report["ok"])

    def test_catalog_references_are_checked(self) -> None:
        case = make_case()
        valid = rubric_document(
            caseId="case-demo",
            criteria=[
                criterion("c-dx", conditions=leaf("list_includes", "diagnosis", match={"name": "dx-alpha"})),
                criterion("c-rx", conditions=leaf("list_includes", "prescriptions", match={"medication": "med-alpha"})),
                criterion("c-test", conditions=leaf("list_includes", "tests", match={"name": "test-alpha"})),
                criterion("c-treat", conditions=leaf("list_includes", "treatments", match={"name": "proc-alpha"})),
                criterion("c-status", conditions=leaf("list_includes", "tests", match={"status": "resulted"})),
            ],
        )
        self.assertTrue(lint_document(valid, case=case)["ok"])
        cases = [
            criterion("c-dx", conditions=leaf("list_includes", "diagnosis", match={"name": "dx-missing"})),
            criterion("c-rx", conditions=leaf("list_includes", "prescriptions", match={"medication": "med-missing"})),
            criterion("c-test", conditions=leaf("list_includes", "tests", match={"name": "test-missing"})),
            criterion("c-treat", conditions=leaf("list_includes", "treatments", match={"name": "proc-missing"})),
        ]
        for entry in cases:
            document = rubric_document(caseId="case-demo", criteria=[entry])
            report = lint_document(document, case=case)
            self.assertFalse(report["ok"], entry)
            self.assertEqual(codes(report), ["unknown_catalog_reference"], entry)
            self.assertEqual(report["problems"][0]["criterionId"], entry["id"])
        bad_type = rubric_document(
            caseId="case-demo",
            criteria=[criterion("c-type", conditions=leaf("list_includes", "diagnosis", match={"name": 5}))],
        )
        self.assertEqual(codes(lint_document(bad_type, case=case)), ["invalid_rubric"])


class ContradictionTests(unittest.TestCase):
    def lint(self, *entries: dict) -> dict:
        return lint_document(rubric_document(*entries))

    def test_field_equals_contradictions(self) -> None:
        cases = [
            leaf("field_equals", "allergy", value="def"),
            leaf("field_contains", "allergy", text="xyz"),
            leaf("field_regex", "allergy", pattern="^z"),
            leaf("evidence_quote", "allergy", quote="zz"),
            leaf("field_equals", "allergy", value="def"),
        ]
        for second in cases:
            report = self.lint(
                criterion("c1", conditions=group("and", leaf("field_equals", "allergy", value="abc"), second))
            )
            self.assertFalse(report["ok"], second)
            self.assertIn("contradiction", codes(report), second)
        fine = group(
            "and",
            leaf("field_equals", "allergy", value="abc"),
            leaf("field_contains", "allergy", text="bc"),
            leaf("field_regex", "allergy", pattern="b"),
            leaf("evidence_quote", "allergy", quote="ab"),
        )
        self.assertTrue(self.lint(criterion("c1", conditions=fine))["ok"])

    def test_nested_and_groups_flatten_for_contradictions(self) -> None:
        inner = group("and", leaf("field_equals", "allergy", value="b"))
        outer = group("and", leaf("field_equals", "allergy", value="a"), inner)
        report = self.lint(criterion("c1", conditions=outer))
        self.assertEqual(codes(report), ["contradiction"])
        or_branch = group("or", group("and", leaf("field_equals", "allergy", value="a"), inner))
        report = self.lint(criterion("c1", conditions=or_branch))
        self.assertEqual(codes(report), ["contradiction"])
        deep = group(
            "and",
            group(
                "and",
                group(
                    "or",
                    group(
                        "and", leaf("field_equals", "allergy", value="a"), leaf("field_equals", "allergy", value="b")
                    ),
                ),
            ),
        )
        report = self.lint(criterion("c1", conditions=deep))
        self.assertEqual(codes(report), ["contradiction"])

    def test_or_branches_are_not_contradictions(self) -> None:
        conditions = group(
            "or",
            leaf("field_equals", "allergy", value="a"),
            leaf("field_equals", "allergy", value="b"),
        )
        self.assertTrue(self.lint(criterion("c1", conditions=conditions))["ok"])

    def test_action_exists_and_absent_conflicts(self) -> None:
        conflict = group(
            "and",
            leaf("action_exists", "tests_ordered"),
            leaf("action_absent", "tests_ordered"),
        )
        report = self.lint(criterion("c1", conditions=conflict))
        self.assertIn("contradiction", codes(report))
        stronger = group(
            "and",
            leaf("action_exists", "tests_ordered", input={"names": ["a", "b"]}),
            leaf("action_absent", "tests_ordered", input={"names": ["a"]}),
        )
        self.assertIn("contradiction", codes(self.lint(criterion("c1", conditions=stronger))))
        same_output = group(
            "and",
            leaf("action_exists", "tests_ordered", output={"accepted": [{"name": "a"}]}),
            leaf("action_absent", "tests_ordered", output={"accepted": []}),
        )
        self.assertIn("contradiction", codes(self.lint(criterion("c1", conditions=same_output))))
        allowed = [
            group(
                "and",
                leaf("action_exists", "tests_ordered", input={"names": ["a"]}),
                leaf("action_absent", "tests_ordered", input={"names": ["b"]}),
            ),
            group(
                "and",
                leaf("action_exists", "tests_ordered", input={"names": ["a"]}),
                leaf("action_absent", "tests_ordered", input={"names": ["a", "b"]}),
            ),
            group(
                "and",
                leaf("action_exists", "tests_ordered", status="failed"),
                leaf("action_absent", "tests_ordered"),
            ),
            group(
                "and",
                leaf("action_exists", "tests_ordered"),
                leaf("action_absent", "tests_ordered", status="failed"),
            ),
            group(
                "and",
                leaf("action_exists", "tests_ordered"),
                leaf("action_absent", "tests_ordered", input={"names": ["a"]}),
            ),
            group(
                "and",
                leaf("action_exists", "tests_ordered"),
                leaf("action_absent", "tests_ordered", output={"accepted": [{"name": "a"}]}),
            ),
            group(
                "and",
                leaf("action_exists", "tests_ordered"),
                leaf("action_absent", "treatments_issued"),
            ),
        ]
        for conditions in allowed:
            report = self.lint(criterion("c1", conditions=conditions))
            self.assertTrue(report["ok"], conditions)


class ReferenceLintTests(unittest.TestCase):
    def test_reference_run_meets_every_criterion(self) -> None:
        report = lint_document(rubric_document(), reference_events=ref_trace())
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["problems"], [])
        self.assertEqual(report["warnings"], [])

    def test_reference_run_unmet_criterion(self) -> None:
        report = lint_document(rubric_document(), reference_events=ref_trace(snapshot=chart()))
        self.assertFalse(report["ok"])
        self.assertEqual(codes(report), ["reference_unmet"])
        self.assertEqual(report["problems"][0]["criterionId"], "c1")

    def test_reference_run_not_submitted(self) -> None:
        report = lint_document(rubric_document(), reference_events=ref_trace(submitted=False))
        self.assertFalse(report["ok"])
        self.assertEqual(codes(report), ["reference_not_submitted"])

    def test_reference_run_missing_snapshot_is_invalid_without_scoring(self) -> None:
        events = [
            envelope("run_started", case_id=None, action="run-0", input={"caseIds": ["case-1"]}),
            envelope("question_asked", action="q-1", input={"question": "哪里不舒服？"}),
            envelope("case_submitted", action="sub-1", output={"timeBudgetExhausted": False, "remainingSeconds": 1}),
        ]
        report = lint_document(rubric_document(), reference_events=events)
        self.assertFalse(report["ok"])
        self.assertEqual(codes(report), ["reference_invalid"])

    def test_reference_with_mixed_run_ids_or_bad_status_reports_invalid(self) -> None:
        mixed = ref_trace()
        mixed[1]["runId"] = "other-run"
        report = lint_document(rubric_document(), reference_events=mixed)
        self.assertFalse(report["ok"])
        self.assertEqual(codes(report), ["reference_invalid"])
        bad_status = ref_trace()
        bad_status[1]["status"] = []
        report = lint_document(rubric_document(), reference_events=bad_status)
        self.assertFalse(report["ok"])
        self.assertIn("reference_invalid", codes(report))

    def test_deep_and_truncated_judge_trees(self) -> None:
        long_history = complete(history="x" * 100_001)
        inner = group(
            "and",
            *[leaf("field_equals", "allergy", value="否认药物过敏史") for _ in range(49)],
            leaf("llm_judge", "history", prompt="判断"),
        )
        deep = group("and", leaf("field_equals", "allergy", value="否认药物过敏史"), inner)
        report = lint_document(
            rubric_document(criterion("c1", conditions=deep)),
            reference_events=ref_trace(long_history),
        )
        self.assertFalse(report["ok"])
        self.assertEqual(codes(report), ["reference_judge_blocked"])
        self.assertEqual(report["warnings"], [])

        alternative = group(
            "or",
            leaf("llm_judge", "history", prompt="判断"),
            leaf("llm_judge", "allergy", prompt="判断"),
        )
        report = lint_document(
            rubric_document(criterion("c1", conditions=alternative)),
            reference_events=ref_trace(long_history),
        )
        self.assertTrue(report["ok"], report)
        self.assertEqual(codes(report, "warnings"), ["reference_judge_unverified"])

        shielded = group(
            "and",
            group(
                "or",
                leaf("llm_judge", "history", prompt="判断"),
                leaf("field_equals", "allergy", value="否认药物过敏史"),
            ),
            leaf("llm_judge", "allergy", prompt="判断"),
        )
        report = lint_document(
            rubric_document(criterion("c1", conditions=shielded)),
            reference_events=ref_trace(long_history),
        )
        self.assertTrue(report["ok"], report)
        self.assertEqual(codes(report, "warnings"), ["reference_judge_unverified"])

    def test_empty_target_judge_fails_reference(self) -> None:
        document = rubric_document(criterion("c1", conditions=leaf("llm_judge", "history", prompt="是否记录了咳嗽")))
        report = lint_document(document, reference_events=ref_trace(complete(history="")))
        self.assertFalse(report["ok"])
        self.assertEqual(codes(report), ["reference_unmet"])

    def test_history_baseline_checks_version_and_immutability(self) -> None:
        baseline = parse_rubric(freeze_rubric(rubric_document()))
        self.assertTrue(lint_document(rubric_document(), baseline=baseline)["ok"])
        edited_v2 = rubric_document(criterion("c1", title="第二版"), version=2)
        self.assertTrue(lint_document(edited_v2, baseline=baseline)["ok"])
        edited_v1 = rubric_document(criterion("c1", title="第二版"), version=1)
        self.assertEqual(codes(lint_document(edited_v1, baseline=baseline)), ["version_not_incremented"])
        bumped = rubric_document(version=2)
        self.assertEqual(codes(lint_document(bumped, baseline=baseline)), ["version_changed_without_edit"])
        moved = rubric_document(caseId="case-2", version=2)
        self.assertEqual(codes(lint_document(moved, baseline=baseline)), ["rubric_history_mismatch"])
        other_id = rubric_document(rubricId="other", version=2)
        self.assertEqual(codes(lint_document(other_id, baseline=baseline)), ["baseline_mismatch"])

    def test_reference_run_for_other_case(self) -> None:
        report = lint_document(rubric_document(caseId="case-other"), reference_events=ref_trace())
        self.assertFalse(report["ok"])
        self.assertIn("reference_not_submitted", codes(report))
        self.assertIn("reference_ungraded", codes(report))

    def test_reference_run_with_actions(self) -> None:
        document = rubric_document(
            criterion(
                "c1",
                conditions=leaf("action_exists", "tests_ordered", input={"names": ["test-alpha"]}),
            )
        )
        self.assertTrue(
            lint_document(document, reference_events=ref_trace(complete(), tests_ordered("test-alpha")))["ok"]
        )
        report = lint_document(document, reference_events=ref_trace())
        self.assertFalse(report["ok"])
        self.assertEqual(codes(report), ["reference_unmet"])

    def test_judge_criterion_with_oversized_target_is_a_problem(self) -> None:
        document = rubric_document(criterion("c1", conditions=leaf("llm_judge", "history", prompt="是否记录了咳嗽")))
        oversized = complete(history="x" * 100_001)
        report = lint_document(document, reference_events=ref_trace(oversized))
        self.assertFalse(report["ok"])
        self.assertEqual(codes(report), ["reference_judge_blocked"])
        self.assertEqual(report["warnings"], [])

    def test_judge_criterion_is_warned_not_proven(self) -> None:
        document = rubric_document(criterion("c1", conditions=leaf("llm_judge", "history", prompt="是否记录了咳嗽")))
        report = lint_document(document, reference_events=ref_trace())
        self.assertTrue(report["ok"])
        self.assertEqual(codes(report, "warnings"), ["reference_judge_unverified"])
        self.assertEqual(report["warnings"][0]["criterionId"], "c1")

    def test_judge_criterion_alongside_unmet_criterion(self) -> None:
        document = rubric_document(
            criterion("c1", conditions=leaf("llm_judge", "history", prompt="判断")),
            criterion("c2", conditions=leaf("field_contains", "allergy", text="不存在")),
        )
        report = lint_document(document, reference_events=ref_trace())
        self.assertFalse(report["ok"])
        self.assertEqual(codes(report), ["reference_unmet"])
        self.assertEqual(report["problems"][0]["criterionId"], "c2")
        self.assertEqual(codes(report, "warnings"), ["reference_judge_unverified"])

    def test_judge_criterion_short_circuited_by_or_is_proven(self) -> None:
        document = rubric_document(
            criterion(
                "c1",
                conditions=group(
                    "or",
                    leaf("field_contains", "allergy", text="过敏"),
                    leaf("llm_judge", "history", prompt="判断"),
                ),
            )
        )
        report = lint_document(document, reference_events=ref_trace())
        self.assertTrue(report["ok"])
        self.assertEqual(report["warnings"], [])


class LintCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def write(self, name: str, document: object) -> Path:
        path = self.root / name
        dump_json(path, document)
        return path

    def test_lint_and_freeze_flow(self) -> None:
        path = self.write("rubric.json", rubric_document())
        original = path.read_bytes()
        code, output = run_cli("lint-rubric", str(path))
        self.assertEqual(code, 0, output)
        self.assertEqual(path.read_bytes(), original)
        self.assertNotIn("written", load_json_text(output))

        code, output = run_cli("lint-rubric", str(path), "--freeze")
        self.assertEqual(code, 0, output)
        frozen = load_json(path)
        self.assertTrue(frozen["frozen"])
        rubric = load_rubric(path, require_frozen=True)
        report = load_json_text(output)
        self.assertTrue(report["written"])
        self.assertTrue(report["frozen"])
        self.assertEqual(report["storedHash"], rubric.hash)
        after_freeze = path.read_bytes()

        code, output = run_cli("lint-rubric", str(path), "--freeze")
        self.assertEqual(code, 0, output)
        report = load_json_text(output)
        self.assertFalse(report["written"])
        self.assertEqual(path.read_bytes(), after_freeze)

    def test_freeze_refuses_problems_and_leaves_file_alone(self) -> None:
        broken = rubric_document(
            criterion(
                "c1",
                conditions=group(
                    "and",
                    leaf("field_equals", "allergy", value="a"),
                    leaf("field_equals", "allergy", value="b"),
                ),
            )
        )
        path = self.write("broken.json", broken)
        before = path.read_bytes()
        code, output = run_cli("lint-rubric", str(path), "--freeze")
        self.assertEqual(code, 1, output)
        self.assertEqual(path.read_bytes(), before)
        report = load_json_text(output)
        self.assertFalse(report["ok"])
        self.assertFalse(report["written"])
        self.assertIn("contradiction", [item["code"] for item in report["problems"]])

    def test_freeze_refuses_edited_frozen_rubric(self) -> None:
        frozen = freeze_rubric(rubric_document())
        frozen["criteria"][0]["title"] = "改过的标题"
        path = self.write("tampered.json", frozen)
        before = path.read_bytes()
        code, output = run_cli("lint-rubric", str(path), "--freeze")
        self.assertEqual(code, 1, output)
        self.assertEqual(path.read_bytes(), before)
        report = load_json_text(output)
        self.assertIn("hash_mismatch", [item["code"] for item in report["problems"]])
        self.assertFalse(report["written"])

    def test_lint_with_case_and_reference_then_freeze_and_score(self) -> None:
        case_document = {
            "caseId": "case-1",
            "initialChart": {"chiefComplaint": "咳嗽两天", "history": "两天前开始咳嗽", "allergy": "否认药物过敏史"},
            "catalog": {
                "tests": [{"name": "test-alpha"}],
                "diagnoses": [{"name": "dx-alpha"}],
                "medications": [{"name": "med-alpha"}],
                "treatments": [{"name": "proc-alpha"}],
            },
            "patientScript": [{"match": "咳", "reply": "咳嗽"}],
            "results": {"test-alpha": {"text": "未见异常"}},
            "rubricRef": "rubric-demo",
        }
        case_path = self.write("case.json", case_document)
        rubric_doc = rubric_document(
            caseId="case-1",
            criteria=[
                criterion("c1", conditions=leaf("field_contains", "allergy", text="否认")),
                criterion(
                    "c2",
                    clinicalImpact=2,
                    taskCentrality=3,
                    conditions=leaf("list_includes", "diagnosis", match={"name": "dx-alpha"}),
                ),
            ],
        )
        rubric_path = self.write("rubric.json", rubric_doc)
        trace_path = self.root / "reference.jsonl"
        snapshot = complete(diagnosis=[{"name": "dx-alpha", "certainty": "confirmed"}])
        write_jsonl(trace_path, ref_trace(snapshot))
        code, output = run_cli(
            "lint-rubric",
            str(rubric_path),
            "--case",
            str(case_path),
            "--reference-run",
            str(trace_path),
            "--freeze",
        )
        self.assertEqual(code, 0, output)
        self.assertTrue(load_json_text(output)["written"])
        code, output = run_cli(
            "score", "--rubric", str(rubric_path), "--trace", str(trace_path), "--output", str(self.root / "score.json")
        )
        self.assertEqual(code, 0, output)
        result = load_json(self.root / "score.json")
        self.assertEqual(result["status"], "graded")
        self.assertEqual(result["rawScore"], 1.0)
        self.assertTrue(result["passed"])

    def test_cli_tool_errors(self) -> None:
        missing = self.root / "missing.json"
        code, output = run_cli("lint-rubric", str(missing))
        self.assertEqual(code, 2)
        broken_json = self.root / "broken.json"
        broken_json.write_text("{not json", encoding="utf-8")
        code, output = run_cli("lint-rubric", str(broken_json))
        self.assertEqual(code, 2)
        rubric = self.write("rubric.json", rubric_document(caseId="case-demo"))
        bad_case = self.root / "bad-case.json"
        bad_case.write_text("{}", encoding="utf-8")
        code, output = run_cli("lint-rubric", str(rubric), "--case", str(bad_case))
        self.assertEqual(code, 2)
        bad_trace = self.root / "bad-trace.jsonl"
        bad_trace.write_text("{not json\n", encoding="utf-8")
        code, output = run_cli("lint-rubric", str(rubric), "--reference-run", str(bad_trace))
        self.assertEqual(code, 2)

    def test_case_problem_exit_code(self) -> None:
        rubric = self.write(
            "rubric.json",
            rubric_document(
                caseId="case-demo",
                criteria=[criterion("c1", conditions=leaf("list_includes", "diagnosis", match={"name": "dx-missing"}))],
            ),
        )
        case_path = self.write("case.json", make_coarse_case())
        code, output = run_cli("lint-rubric", str(rubric), "--case", str(case_path))
        self.assertEqual(code, 1, output)
        self.assertIn("unknown_catalog_reference", output)

    def test_lint_reports_hash_mismatch_and_invalid_reference_without_exit_two(self) -> None:
        frozen = freeze_rubric(rubric_document())
        frozen["criteria"][0]["title"] = "改过的标题"
        path = self.write("tampered.json", frozen)
        reference = self.root / "reference.jsonl"
        write_jsonl(reference, ref_trace())
        code, output = run_cli("lint-rubric", str(path), "--reference-run", str(reference))
        self.assertEqual(code, 1, output)
        report = load_json_text(output)
        self.assertEqual([item["code"] for item in report["problems"]], ["hash_mismatch"])

    def test_lint_baseline_cli(self) -> None:
        baseline = self.write("baseline.json", freeze_rubric(rubric_document()))
        edited_v1 = self.write("edited-v1.json", rubric_document(criterion("c1", title="第二版"), version=1))
        edited_v2 = self.write("edited-v2.json", rubric_document(criterion("c1", title="第二版"), version=2))
        code, output = run_cli("lint-rubric", str(edited_v1), "--baseline", str(baseline))
        self.assertEqual(code, 1, output)
        self.assertIn("version_not_incremented", output)
        code, output = run_cli("lint-rubric", str(edited_v2), "--baseline", str(baseline))
        self.assertEqual(code, 0, output)
        unfrozen = self.write("unfrozen.json", rubric_document())
        code, output = run_cli("lint-rubric", str(edited_v2), "--baseline", str(unfrozen))
        self.assertEqual(code, 2, output)

    def test_freeze_refuses_when_file_changes_during_lint(self) -> None:
        path = self.write("rubric.json", rubric_document())
        changed = rubric_document(criterion("c1", title="并发改过的标题"))
        original = lint_module.lint_document

        def mutating(*args: object, **kwargs: object) -> dict:
            report = original(*args, **kwargs)
            dump_json(path, changed)
            return report

        with mock.patch.object(lint_module, "lint_document", mutating):
            code, output = run_cli("lint-rubric", str(path), "--freeze")
        self.assertEqual(code, 2, output)
        self.assertIn("changed while linting", output)
        self.assertEqual(load_json(path), changed)


class IntegrationTests(unittest.TestCase):
    def test_mock_clinic_trace_lints_freezes_and_scores_full(self) -> None:
        case = parse_case(case_document())
        session = Session(case, run_id="run-demo")
        session.invoke("ask_patient", {"question": "咳嗽多久了？"})
        session.invoke("order_test", {"names": ["test-alpha"]})
        session.invoke("save_diagnosis", {"items": [{"name": "dx-alpha", "certainty": "confirmed"}]})
        session.invoke("save_instructions", {"instructions": "多饮水，注意休息"})
        session.invoke("submit", {})
        document = rubric_document(
            caseId="case-demo",
            criteria=[
                criterion(
                    "c1",
                    conditions=leaf(
                        "action_exists",
                        "tests_ordered",
                        input={"names": ["test-alpha"]},
                        output={"accepted": [{"name": "test-alpha"}]},
                    ),
                ),
                criterion(
                    "c2",
                    clinicalImpact=2,
                    taskCentrality=3,
                    conditions=leaf("list_includes", "diagnosis", match={"name": "dx-alpha", "certainty": "confirmed"}),
                ),
                criterion("c3", conditions=leaf("field_contains", "allergy", text="否认")),
                criterion("c4", conditions=leaf("field_contains", "instructions", text="多饮水")),
            ],
        )
        events = session.events
        report = lint_document(document, case=case, reference_events=events)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["warnings"], [])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rubric_path = root / "rubric.json"
            case_path = root / "case.json"
            trace_path = root / "trace.jsonl"
            dump_json(rubric_path, document)
            dump_json(case_path, case_document())
            write_jsonl(trace_path, events)
            code, output = run_cli(
                "lint-rubric",
                str(rubric_path),
                "--case",
                str(case_path),
                "--reference-run",
                str(trace_path),
                "--freeze",
            )
            self.assertEqual(code, 0, output)
            code, output = run_cli(
                "score",
                "--rubric",
                str(rubric_path),
                "--trace",
                str(trace_path),
                "--output",
                str(root / "score.json"),
            )
            self.assertEqual(code, 0, output)
            result = load_json(root / "score.json")
            self.assertEqual(result["status"], "graded")
            self.assertEqual(result["rawScore"], 1.0)
            self.assertTrue(result["passed"])
            self.assertEqual(result["criticalMissed"], [])


def make_coarse_case() -> dict:
    return {
        "caseId": "case-demo",
        "catalog": {
            "tests": [{"name": "test-alpha"}],
            "diagnoses": [{"name": "dx-alpha"}],
            "medications": [{"name": "med-alpha"}],
            "treatments": [{"name": "proc-alpha"}],
        },
        "results": {"test-alpha": {"text": "ok"}},
    }


def load_json_text(output: str) -> object:
    import json

    return json.loads(output)


class R3LintTests(unittest.TestCase):
    def test_baseline_distinguishes_booleans_from_numbers(self) -> None:
        base_doc = rubric_document(
            criterion("c1", conditions=leaf("action_exists", "chart_read", output={"flag": True}))
        )
        changed_doc = rubric_document(
            criterion("c1", conditions=leaf("action_exists", "chart_read", output={"flag": 1}))
        )
        self.assertNotEqual(parse_rubric(base_doc).hash, parse_rubric(changed_doc).hash)
        baseline = parse_rubric(freeze_rubric(base_doc))
        report = lint_document(changed_doc, baseline=baseline)
        self.assertIn("version_not_incremented", codes(report))
        bumped = lint_document({**changed_doc, "version": 2}, baseline=baseline)
        self.assertTrue(bumped["ok"], bumped)
        self.assertNotIn("version_changed_without_edit", codes(bumped))

    def test_outer_and_constraints_reach_or_branches(self) -> None:
        conditions = group(
            "and",
            leaf("field_equals", "allergy", value="a"),
            group("or", leaf("field_equals", "allergy", value="b"), leaf("field_equals", "allergy", value="c")),
        )
        report = lint_document(rubric_document(criterion("c1", conditions=conditions)))
        self.assertIn("contradiction", codes(report))
        satisfiable = group(
            "and",
            leaf("field_equals", "allergy", value="a"),
            group("or", leaf("field_equals", "allergy", value="a"), leaf("field_equals", "allergy", value="c")),
        )
        self.assertTrue(lint_document(rubric_document(criterion("c1", conditions=satisfiable)))["ok"])

    def test_multiple_action_absent_leaves_cover_default_statuses(self) -> None:
        covered = group(
            "and",
            leaf("action_exists", "chart_read"),
            leaf("action_absent", "chart_read", status="success"),
            leaf("action_absent", "chart_read", status="partial"),
        )
        self.assertIn("contradiction", codes(lint_document(rubric_document(criterion("c1", conditions=covered)))))
        remaining = group(
            "and",
            leaf("action_exists", "chart_read"),
            leaf("action_absent", "chart_read", status="success"),
        )
        self.assertTrue(lint_document(rubric_document(criterion("c1", conditions=remaining)))["ok"])

    def test_empty_field_judge_conflicts_with_empty_equals(self) -> None:
        conditions = group(
            "and",
            leaf("field_equals", "allergy", value=""),
            leaf("llm_judge", "allergy", prompt="判断是否记录"),
        )
        self.assertIn("contradiction", codes(lint_document(rubric_document(criterion("c1", conditions=conditions)))))
        only_judge = leaf("llm_judge", "allergy", prompt="判断是否记录")
        self.assertTrue(lint_document(rubric_document(criterion("c1", conditions=only_judge)))["ok"])


class R3FreezeTests(unittest.TestCase):
    def test_freeze_checks_identity_after_temp_preparation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "rubric.json"
            dump_json(path, rubric_document())
            changed = rubric_document(criterion("c1", title="并发改过的标题"))
            original = lint_module.shutil.copymode

            def mutate_after_temp(src: object, dst: object) -> None:
                path.write_text(lint_module.json.dumps(changed), encoding="utf-8")
                original(src, dst)  # type: ignore[arg-type]

            with mock.patch.object(lint_module.shutil, "copymode", mutate_after_temp):
                code, output = run_cli("lint-rubric", str(path), "--freeze")
            self.assertEqual(code, 2, output)
            self.assertIn("changed while linting", output)
            self.assertEqual(load_json(path), changed)
            self.assertEqual([item.name for item in root.iterdir()], ["rubric.json"])


class R4LintTests(unittest.TestCase):
    def test_multiple_or_groups_must_have_a_common_branch(self) -> None:
        impossible = group(
            "and",
            group("or", leaf("field_equals", "allergy", value="A"), leaf("field_equals", "allergy", value="B")),
            group("or", leaf("field_equals", "allergy", value="C"), leaf("field_equals", "allergy", value="D")),
        )
        report = lint_document(rubric_document(criterion("c1", conditions=impossible)))
        self.assertIn("contradiction", codes(report))
        satisfiable = group(
            "and",
            group("or", leaf("field_equals", "allergy", value="A"), leaf("field_equals", "allergy", value="B")),
            group("or", leaf("field_equals", "allergy", value="B"), leaf("field_equals", "allergy", value="C")),
        )
        self.assertTrue(lint_document(rubric_document(criterion("c1", conditions=satisfiable)))["ok"])

    def test_action_absent_chart_snapshot_cannot_be_satisfied_when_graded(self) -> None:
        default = leaf("action_absent", "chart_snapshot")
        self.assertIn("contradiction", codes(lint_document(rubric_document(criterion("c1", conditions=default)))))
        with_success = leaf("action_absent", "chart_snapshot", status=["failed", "success"])
        self.assertIn("contradiction", codes(lint_document(rubric_document(criterion("c1", conditions=with_success)))))
        only_failed = leaf("action_absent", "chart_snapshot", status="failed")
        self.assertTrue(lint_document(rubric_document(criterion("c1", conditions=only_failed)))["ok"])


class R4FreezeSymlinkTests(unittest.TestCase):
    def test_freeze_refuses_retargeted_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = root / "first.json"
            second = root / "second.json"
            link = root / "rubric.json"
            first_doc = rubric_document()
            second_doc = rubric_document(criterion("c1", title="第二份"))
            dump_json(first, first_doc)
            dump_json(second, second_doc)
            os.symlink(first, link)
            original = lint_module.shutil.copymode

            def retarget(src: object, dst: object) -> None:
                original(src, dst)  # type: ignore[arg-type]
                link.unlink()
                os.symlink(second, link)

            with mock.patch.object(lint_module.shutil, "copymode", retarget):
                code, output = run_cli("lint-rubric", str(link), "--freeze")
            self.assertEqual(code, 2, output)
            self.assertIn("changed while linting", output)
            self.assertEqual(load_json(first), first_doc)
            self.assertEqual(load_json(second), second_doc)
            self.assertEqual(sorted(item.name for item in root.iterdir()), ["first.json", "rubric.json", "second.json"])


if __name__ == "__main__":
    unittest.main()
