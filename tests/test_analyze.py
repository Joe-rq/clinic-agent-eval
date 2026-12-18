from __future__ import annotations

import unittest

from clinic_eval.analyze import plan_state_mismatches, summarize
from helpers import (
    case_with,
    chart,
    complete,
    consistent_case,
    envelope,
    issued,
    prescription,
    test_item,
    tests_ordered,
    treatment,
    ts,
    valid_case,
)


def codes(events: list[dict]) -> list[str]:
    return [failure["failureId"] for failure in summarize(events)["cases"]["case-1"]["failures"]]


def instructions(text: str) -> dict:
    return envelope(
        "instructions_saved", action=f"i-{text}", input={"instructions": text}, output={"instructions": text}
    )


def rejected(code: str, action: str) -> dict:
    return envelope("tests_ordered", action=action, status="failed", errorCode=code)


class SummarizeTests(unittest.TestCase):
    def test_case_state_comes_from_the_snapshot(self) -> None:
        snapshot = complete(
            tests=[test_item("test-alpha"), test_item("test-beta", "pending", None)],
            diagnosis=[{"name": "dx-alpha", "certainty": "confirmed"}],
            instructions="多饮水",
        )
        summary = summarize(valid_case(snapshot=snapshot))
        case = summary["cases"]["case-1"]
        self.assertTrue(case["hasSnapshot"])
        self.assertTrue(case["submitted"])
        self.assertEqual((case["testsOrdered"], case["testsResulted"]), (2, 1))
        self.assertEqual(case["diagnosis"], ["dx-alpha"])
        self.assertEqual(case["prescriptionCount"], 0)
        self.assertEqual(case["instructionsLength"], 3)
        self.assertEqual(case["finalState"], snapshot)
        self.assertEqual((case["failures"], summary["failureCounts"]), ([], {}))

    def test_run_level_events_are_not_cases(self) -> None:
        summary = summarize([envelope("run_started", case_id=None), *valid_case(snapshot=complete())])
        self.assertEqual(summary["caseCount"], 1)
        self.assertEqual(list(summary["cases"]), ["case-1"])
        self.assertEqual(summary["eventTypes"]["run_started"], 1)

    def test_counters(self) -> None:
        incomplete = envelope("chart_read", action="x-2", status="failed", durationMs=0)
        del incomplete["errorCode"]
        events = [
            envelope("run_started", case_id=None),
            envelope("custom_tool", action="x-1", durationMs=0),
            incomplete,
            *valid_case(snapshot=complete()),
        ]
        summary = summarize(events, metadata={"agent": "scripted", "mode": "tools"})
        self.assertEqual(summary["eventCount"], 6)
        self.assertEqual(summary["errorCount"], 1)
        self.assertEqual(
            summary["schemaCompleteness"],
            {"completeEvents": 5, "completeness": round(5 / 6, 4), "zeroDurationRate": round(2 / 6, 4)},
        )
        self.assertEqual(summary["metadata"], {"agent": "scripted", "mode": "tools"})
        self.assertEqual(summary["failureCounts"], {})

    def test_empty_trace_does_not_look_perfect(self) -> None:
        summary = summarize([])
        self.assertEqual(
            summary["schemaCompleteness"], {"completeEvents": 0, "completeness": None, "zeroDurationRate": None}
        )
        self.assertEqual((summary["caseCount"], summary["cases"]), (0, {}))

    def test_metadata_that_is_not_an_object_is_ignored(self) -> None:
        self.assertEqual(summarize([], metadata=[1, 2])["metadata"], {})

    def test_cases_keep_first_appearance_order(self) -> None:
        events = [*valid_case("b"), *valid_case("a", snapshot=complete())]
        for index, event in enumerate(events):
            event["caseId"] = "case-2" if index < 3 else "case-1"
        summary = summarize(events)
        self.assertEqual(list(summary["cases"]), ["case-2", "case-1"])
        self.assertEqual(summary["caseCount"], 2)

    def test_only_string_case_ids_are_cases(self) -> None:
        events = [
            envelope("chart_read", action=f"x-{index}", case_id=case_id)
            for index, case_id in enumerate((1, "", "  ", None))
        ]
        self.assertEqual(summarize(events)["caseCount"], 0)

    def test_questions_are_collected(self) -> None:
        events = [
            envelope("question_asked", action="q-1", input={"question": "多久了？"}),
            envelope("question_asked", action="q-2", input={"question": "有过敏吗？"}),
            *valid_case(snapshot=complete())[1:],
        ]
        case = summarize(events)["cases"]["case-1"]
        self.assertEqual((case["questionCount"], case["eventCount"]), (2, 4))
        self.assertEqual([question["question"] for question in case["questions"]], ["多久了？", "有过敏吗？"])

    def test_question_count_counts_effective_questions(self) -> None:
        events = [
            envelope("question_asked", action="q-1", input={"question": "多久了？"}),
            envelope("question_asked", action="q-2", status="skipped", input={"question": "有过敏吗？"}),
            *valid_case(snapshot=complete())[1:],
        ]
        case = summarize(events)["cases"]["case-1"]
        self.assertEqual((case["questionCount"], case["questionAttemptCount"]), (1, 2))

    def test_long_text_is_clipped_in_the_summary(self) -> None:
        events = [
            envelope("question_asked", action="q-1", input={"question": "长" * 5000}),
            *valid_case(snapshot=complete())[1:],
        ]
        question = summarize(events)["cases"]["case-1"]["questions"][0]["question"]
        self.assertEqual(len(question), 201)
        self.assertTrue(question.endswith("…"))

    def test_gaps_of_sixty_seconds_and_more(self) -> None:
        events = [
            envelope("question_asked", action="q-1", ts=ts(0)),
            envelope("tests_ordered", action="o-1", ts=ts(59)),
            envelope("results_read", action="r-1", ts=ts(150)),
            envelope("chart_snapshot", action="s-1", ts=ts(160), output=complete()),
            envelope("case_submitted", action="p-1", ts=ts(161)),
        ]
        case = summarize(events)["cases"]["case-1"]
        self.assertEqual(len(case["gapsGe60s"]), 1)
        gap = case["gapsGe60s"][0]
        self.assertEqual((gap["seconds"], gap["fromTool"], gap["toTool"]), (91.0, "tests_ordered", "results_read"))
        self.assertEqual(case["spanSeconds"], 161.0)
        self.assertEqual((case["firstTs"][:19], case["lastTs"][:19]), ("2026-01-01T00:00:00", "2026-01-01T00:02:41"))

    def test_mixed_naive_and_aware_timestamps_do_not_crash(self) -> None:
        events = [
            envelope("question_asked", action="q-1", ts="2026-01-01T08:00:00+08:00"),
            envelope("tests_ordered", action="o-1", ts="2026-01-01T00:00:01"),
            envelope("chart_snapshot", action="s-1", ts="2026-01-01T00:00:02Z", output=complete()),
            envelope("case_submitted", action="p-1", ts="2026-01-01T00:00:03Z"),
        ]
        case = summarize(events)["cases"]["case-1"]
        self.assertEqual(case["spanSeconds"], 3.0)
        self.assertEqual(case["eventCount"], 4)


class AuditTests(unittest.TestCase):
    def test_submitted_without_snapshot_is_e09(self) -> None:
        events = [envelope("question_asked", action="q-1"), *valid_case()[2:]]
        summary = summarize(events)
        case = summary["cases"]["case-1"]
        self.assertEqual(codes(events), ["E09"])
        self.assertEqual((case["failures"][0]["tool"], case["failures"][0]["source"]), ("case_submitted", "audit"))
        self.assertEqual(summary["failureCounts"], {"E09": 1})
        self.assertFalse(case["hasSnapshot"])

    def test_a_snapshot_written_after_the_submission_does_not_count(self) -> None:
        events = [
            envelope("question_asked", action="q-1", input={"question": "多久了？"}),
            envelope("case_submitted", action="p-1"),
            envelope("chart_snapshot", action="s-1", output=complete()),
        ]
        summary = summarize(events)
        self.assertFalse(summary["cases"]["case-1"]["hasSnapshot"])
        self.assertEqual(summary["failureCounts"], {"E09": 1})

    def test_a_run_level_failure_is_counted_and_listed(self) -> None:
        summary = summarize([envelope("error", case_id=None, errorCode="RATE_LIMITED")])
        self.assertEqual(summary["failureCounts"], {"E10": 1})
        self.assertEqual([failure["failureId"] for failure in summary["runFailures"]], ["E10"])
        self.assertEqual(summary["caseCount"], 0)

    def test_two_events_reporting_the_same_audit_code_count_once(self) -> None:
        events = [
            envelope("chart_read", action="r-1", failureId="E13"),
            envelope("chart_read", action="r-2", errorCode="PLAN_STATE_MISMATCH"),
        ]
        self.assertEqual(summarize(events)["failureCounts"], {"E13": 1})

    def test_a_failed_attempts_budget_flag_does_not_carry_over(self) -> None:
        question, snapshot, submitted = valid_case(snapshot=complete())
        failed = envelope(
            "case_submitted",
            action="p-0",
            status="failed",
            errorCode="SUBMIT_STATE_UNKNOWN",
            output={"timeBudgetExhausted": True},
        )
        summary = summarize([question, snapshot, failed, submitted])
        self.assertFalse(summary["cases"]["case-1"]["timeBudgetExhausted"])
        self.assertEqual(summary["failureCounts"], {"E02": 1})

    def test_a_skipped_question_is_not_an_interview(self) -> None:
        events = [
            envelope("question_asked", action="q-1", status="skipped", input={"question": "多久了？"}),
            envelope("chart_snapshot", action="s-1", output=chart()),
            envelope("case_submitted", action="p-1"),
        ]
        case = summarize(events)["cases"]["case-1"]
        self.assertEqual(case["failures"][0]["failureId"], "E12")
        self.assertIn("no interview questions", case["failures"][0]["reason"])

    def test_remaining_seconds_come_from_the_submission(self) -> None:
        question, snapshot, submitted = valid_case(snapshot=complete(remainingSeconds=100))
        submitted = {**submitted, "output": {"timeBudgetExhausted": False, "remainingSeconds": 7}}
        self.assertEqual(summarize([question, snapshot, submitted])["cases"]["case-1"]["remainingSecondsAtSubmit"], 7)
        self.assertIsNone(summarize([question, snapshot])["cases"]["case-1"]["remainingSecondsAtSubmit"])

    def test_the_first_successful_submission_fixes_the_evidence(self) -> None:
        events = [
            envelope(
                "case_submitted", action="p-1", ts=ts(1), output={"timeBudgetExhausted": True, "remainingSeconds": 0}
            ),
            envelope(
                "case_submitted", action="p-2", ts=ts(2), output={"timeBudgetExhausted": False, "remainingSeconds": 1}
            ),
        ]
        summary = summarize(events)
        failures = summary["cases"]["case-1"]["failures"]
        self.assertEqual([(f["failureId"], f["ts"]) for f in failures], [("E09", ts(1)), ("E14", ts(1))])
        self.assertEqual(summary["cases"]["case-1"]["remainingSecondsAtSubmit"], 0)

    def test_audit_timestamps_point_at_their_evidence(self) -> None:
        events = [
            envelope("question_asked", action="q-1", ts=ts(0), input={"question": "多久了？"}),
            envelope("chart_snapshot", action="s-1", ts=ts(1), output=chart()),
            envelope("case_submitted", action="p-1", ts=ts(2)),
            envelope("handoff", action="h-1", ts=ts(72)),
        ]
        failures = summarize(events)["cases"]["case-1"]["failures"]
        self.assertEqual([(failure["failureId"], failure["ts"]) for failure in failures], [("E12", ts(1))])

    def test_events_after_the_submission_do_not_change_the_audit(self) -> None:
        question, snapshot, submitted = valid_case(snapshot=complete())
        late_question = envelope("question_asked", action="q-9", input={"question": "还疼吗？"})
        late_write = envelope(
            "instructions_saved", action="i-9", input={"instructions": "别的"}, output={"instructions": "别的"}
        )
        late_budget = envelope("chart_snapshot", action="s-9", output=complete(timeBudgetExhausted=True))
        self.assertEqual(summarize([snapshot, submitted, late_question])["failureCounts"], {"E12": 1})
        self.assertEqual(summarize([question, snapshot, submitted, late_write])["failureCounts"], {})
        self.assertEqual(summarize([question, snapshot, submitted, late_budget])["failureCounts"], {})
        self.assertEqual(summarize([snapshot, submitted, late_budget])["failureCounts"], {"E12": 1})

    def test_a_snapshot_without_a_chart_is_not_a_snapshot(self) -> None:
        for output in (None, {}, [], "chart"):
            with self.subTest(output=output):
                events = valid_case()
                events[1]["output"] = output
                case = summarize(events)["cases"]["case-1"]
                self.assertFalse(case["hasSnapshot"])
                self.assertIn("E09", codes(events))

    def test_a_rejected_submission_is_not_a_submission(self) -> None:
        events = valid_case(snapshot=complete())
        events[-1].update(status="failed", errorCode="SUBMIT_STATE_UNKNOWN")
        case = summarize(events)["cases"]["case-1"]
        self.assertFalse(case["submitted"])
        self.assertTrue(case["hasSnapshot"])
        self.assertEqual(codes(events), ["E02"])

    def test_missing_required_information_is_e12(self) -> None:
        events = [envelope("chart_snapshot", action="s-1", output=chart()), envelope("case_submitted", action="p-1")]
        case = summarize(events)["cases"]["case-1"]
        self.assertEqual(codes(events), ["E12"])
        reason = "no interview questions; allergy empty; chiefComplaint empty; history empty"
        self.assertEqual((case["failures"][0]["tool"], case["failures"][0]["reason"]), ("chart_snapshot", reason))

    def test_unsubmitted_incomplete_case_is_not_audited(self) -> None:
        self.assertEqual(codes([envelope("chart_snapshot", action="s-1", output=chart())]), [])

    def test_exhausted_budget_is_audited_once_per_case(self) -> None:
        events = valid_case(snapshot=complete(timeBudgetExhausted=True, remainingSeconds=0))
        events[-1]["output"] = {"timeBudgetExhausted": True, "remainingSeconds": 0}
        case = summarize(events)["cases"]["case-1"]
        self.assertTrue(case["timeBudgetExhausted"])
        self.assertEqual(case["remainingSecondsAtSubmit"], 0)
        self.assertEqual(codes(events), ["E14"])
        self.assertEqual(case["failures"][0]["tool"], "case_submitted")
        events.insert(1, rejected("TIME_BUDGET_EXHAUSTED", "o-1"))
        self.assertEqual(codes(events), ["E14"])

    def test_unsubmitted_case_with_exhausted_budget_is_not_audited(self) -> None:
        events = [
            envelope("question_asked", action="q-1"),
            envelope("chart_snapshot", action="s-1", output=complete(timeBudgetExhausted=True)),
        ]
        case = summarize(events)["cases"]["case-1"]
        self.assertTrue(case["timeBudgetExhausted"])
        self.assertEqual(case["failures"], [])

    def test_the_budget_flag_is_only_read_from_a_snapshot_or_a_submission(self) -> None:
        events = [
            envelope("question_asked", action="q-1", output={"timeBudgetExhausted": True}),
            *valid_case(snapshot=complete())[1:],
        ]
        self.assertFalse(summarize(events)["cases"]["case-1"]["timeBudgetExhausted"])

    def test_an_audit_never_repeats_what_an_event_already_reported(self) -> None:
        question, _, submitted = valid_case(snapshot=complete())
        no_snapshot = [question, rejected("TRACE_INCOMPLETE", "r-1"), submitted]
        self.assertEqual(summarize(no_snapshot)["failureCounts"], {"E09": 1})

        incomplete = [
            rejected("REQUIRED_INFORMATION_MISSING", "r-1"),
            envelope("chart_snapshot", action="s-1", output=chart()),
            submitted,
        ]
        self.assertEqual(summarize(incomplete)["failureCounts"], {"E12": 1})

        drifted = [
            envelope("chart_read", action="r-1", failureId="E13"),
            *case_with(
                complete(prescriptions=[prescription(frequency="每日2次")]), issued(prescription(frequency="每日3次"))
            ),
        ]
        summary = summarize(drifted)
        self.assertEqual(summary["failureCounts"], {"E13": 1})
        self.assertEqual(len(summary["cases"]["case-1"]["planStateMismatches"]), 1)

    def test_several_mismatches_are_all_listed_but_count_once_per_case(self) -> None:
        rows = [prescription(frequency="每日2次"), prescription(frequency="每日2次")]
        events = case_with(
            complete(prescriptions=rows), issued(prescription(frequency="每日3次"), prescription(frequency="每日4次"))
        )
        case = summarize(events)["cases"]["case-1"]
        self.assertEqual([mismatch["expected"] for mismatch in case["planStateMismatches"]], ["每日3次", "每日4次"])
        self.assertEqual(summarize(events)["failureCounts"], {"E13": 1})
        self.assertTrue(case["failures"][0]["reason"].startswith("2 mismatches; first: frequency (row 0):"))


class PlanStateMismatchTests(unittest.TestCase):
    def test_a_consistent_case_has_no_mismatch(self) -> None:
        summary = summarize(consistent_case())
        self.assertEqual(summary["failureCounts"], {})
        self.assertEqual(summary["cases"]["case-1"]["planStateMismatches"], [])
        self.assertEqual(summary["cases"]["case-1"]["failures"], [])

    def test_a_matching_order_produces_no_mismatch(self) -> None:
        event = tests_ordered("test-alpha")
        archived = chart(
            tests=[test_item("test-alpha", "resulted", "WBC 6.1"), test_item("test-beta", "pending", None)]
        )
        self.assertEqual(plan_state_mismatches([event, tests_ordered("test-beta")], archived), [])

    def test_clinic_derived_fields_are_not_compared(self) -> None:
        row = prescription()
        archived = prescription(quantity=99, quantityUnit="箱", doseUnit="粒")
        self.assertEqual(plan_state_mismatches([issued(row)], complete(prescriptions=[archived])), [])

    def test_only_the_fields_the_agent_supplied_are_compared(self) -> None:
        planned = prescription(days=None)
        del planned["days"]
        self.assertEqual(plan_state_mismatches([issued(planned)], complete(prescriptions=[prescription(days=30)])), [])

    def test_archived_row_drift_is_e13(self) -> None:
        events = case_with(
            complete(prescriptions=[prescription(frequency="每日2次")]), issued(prescription(frequency="每日3次"))
        )
        case = summarize(events)["cases"]["case-1"]
        self.assertEqual(codes(events), ["E13"])
        mismatch = case["planStateMismatches"][0]
        self.assertEqual(
            (mismatch["tool"], mismatch["field"], mismatch["expected"], mismatch["actual"], mismatch["row"]),
            ("prescriptions_issued", "frequency", "每日3次", "每日2次", 0),
        )
        self.assertIn("frequency (row 0): planned '每日3次', archived '每日2次'", case["failures"][0]["reason"])

    def test_numeric_equivalence_is_not_a_mismatch(self) -> None:
        events = case_with(complete(prescriptions=[prescription(dose=2)]), issued(prescription(dose="2")))
        self.assertEqual(summarize(events)["failureCounts"], {})

    def test_dose_with_unit_against_bare_number_is_a_mismatch(self) -> None:
        mismatch = plan_state_mismatches(
            [issued(prescription(dose="2片"))], complete(prescriptions=[prescription(dose=2)])
        )[0]
        self.assertEqual(mismatch["field"], "dose")

    def test_rejected_rows_are_not_compared(self) -> None:
        row = prescription(medication="med-beta")
        self.assertEqual(plan_state_mismatches([issued(row, accepted=())], complete(prescriptions=[])), [])

    def test_rows_are_aligned_by_accepted_order(self) -> None:
        first, second, third = (
            prescription(medication="med-alpha"),
            prescription(medication="med-beta"),
            prescription(medication="med-gamma"),
        )
        event = issued(first, second, third, accepted=(0, 2))
        self.assertEqual(plan_state_mismatches([event], complete(prescriptions=[first, third])), [])
        mismatch = plan_state_mismatches(
            [event], complete(prescriptions=[first, prescription(medication="med-delta")])
        )[0]
        self.assertEqual(
            (mismatch["field"], mismatch["expected"], mismatch["actual"], mismatch["row"]),
            ("medication", "med-gamma", "med-delta", 1),
        )

    def test_an_accepted_empty_row_keeps_its_place_and_out_of_range_rows_are_skipped(self) -> None:
        event = envelope(
            "prescriptions_issued",
            action="rx-1",
            input={"rows": ["garbage"]},
            output={"accepted": [{"index": 0, "row": {}}, {"index": 3, "row": {}}], "rejected": []},
        )
        mismatches = plan_state_mismatches([event], complete(prescriptions=[]))
        self.assertEqual(
            [(m["field"], m["expected"], m["actual"]) for m in mismatches],
            [("prescriptions[0]", "archived", "absent")],
        )

    def test_an_empty_row_does_not_shift_the_rows_after_it(self) -> None:
        rows = complete(prescriptions=[prescription(dose=1), prescription(dose=2)])
        self.assertEqual(plan_state_mismatches([issued({}, {"dose": 2})], rows), [])

    def test_missing_archived_row(self) -> None:
        mismatch = plan_state_mismatches([issued(prescription())], complete(prescriptions=[]))[0]
        self.assertEqual(
            (mismatch["field"], mismatch["expected"], mismatch["actual"]), ("prescriptions[0]", "archived", "absent")
        )

    def test_last_write_wins_for_replacing_tools(self) -> None:
        events = [
            instructions("初稿"),
            instructions("定稿"),
            envelope("diagnosis_saved", action="d-1", input={"items": [{"name": "dx-old"}]}, output={"diagnosis": []}),
            envelope("diagnosis_saved", action="d-2", input={"items": [{"name": "dx-new"}]}, output={"diagnosis": []}),
        ]
        snapshot = complete(instructions="定稿", diagnosis=[{"name": "dx-new", "certainty": "confirmed"}])
        self.assertEqual(plan_state_mismatches(events, snapshot), [])
        snapshot = complete(instructions="初稿", diagnosis=[{"name": "dx-old", "certainty": "confirmed"}])
        fields = sorted(mismatch["field"] for mismatch in plan_state_mismatches(events, snapshot))
        self.assertEqual(fields, ["diagnosis", "instructions"])

    def test_large_integers_are_compared_exactly(self) -> None:
        two = 2**53
        events = case_with(complete(prescriptions=[prescription(dose=two + 1)]), issued(prescription(dose=two)))
        self.assertEqual(summarize(events)["failureCounts"], {"E13": 1})

    def test_skipped_replacement_does_not_override_the_last_successful_write(self) -> None:
        saved = envelope(
            "instructions_saved", action="i-1", input={"instructions": "多饮水"}, output={"instructions": "多饮水"}
        )
        skipped = envelope("instructions_saved", action="i-2", status="skipped", input={"instructions": "别的"})
        events = case_with(complete(instructions="多饮水"), saved, skipped)
        self.assertEqual(summarize(events)["failureCounts"], {})

    def test_an_empty_replacement_is_compared(self) -> None:
        cleared = envelope("instructions_saved", action="i-1", input={"instructions": ""}, output={"instructions": ""})
        events = case_with(complete(instructions="多饮水"), cleared)
        self.assertEqual(summarize(events)["failureCounts"], {"E13": 1})

    def test_an_empty_diagnosis_list_is_compared(self) -> None:
        cleared = envelope("diagnosis_saved", action="d-1", input={"items": []}, output={"diagnosis": []})
        events = case_with(complete(diagnosis=[{"name": "dx-alpha", "certainty": "confirmed"}]), cleared)
        self.assertEqual(summarize(events)["failureCounts"], {"E13": 1})

    def test_partial_append_is_audited_and_a_skipped_append_is_not(self) -> None:
        partial = tests_ordered("X")
        partial.update(status="partial", output={"accepted": [{"index": 0}]})
        self.assertEqual(summarize(case_with(complete(), partial))["failureCounts"], {"E13": 1})
        skipped = tests_ordered("X")
        skipped.update(status="skipped", output={"accepted": [{"index": 0}]})
        self.assertEqual(summarize(case_with(complete(), skipped))["failureCounts"], {})

    def test_mismatches_at_the_same_time_keep_event_order(self) -> None:
        events = case_with(
            complete(),
            envelope("instructions_saved", action="i-1", input={"instructions": "first"}),
            tests_ordered("later"),
        )
        mismatches = summarize(events)["cases"]["case-1"]["planStateMismatches"]
        self.assertEqual([mismatch["tool"] for mismatch in mismatches], ["instructions_saved", "tests_ordered"])

    def test_underscored_numbers_are_not_numbers(self) -> None:
        events = case_with(complete(prescriptions=[prescription(dose=12)]), issued(prescription(dose="1__2")))
        self.assertEqual(summarize(events)["failureCounts"], {"E13": 1})

    def test_derived_diagnosis_names_are_clipped(self) -> None:
        events = valid_case(snapshot=complete(diagnosis=[{"name": "a" * 1000, "certainty": "possible"}]))
        case = summarize(events)["cases"]["case-1"]
        self.assertEqual(len(case["diagnosis"][0]), 201)
        self.assertEqual(len(case["finalState"]["diagnosis"][0]["name"]), 1000)

    def test_a_malformed_successful_replacement_is_a_mismatch(self) -> None:
        bad = envelope("instructions_saved", action="i-1", input={"instructions": None}, output={"instructions": ""})
        self.assertEqual(summarize(case_with(complete(instructions="B"), bad))["failureCounts"], {"E13": 1})

    def test_failed_writes_are_ignored(self) -> None:
        event = envelope(
            "instructions_saved", action="i-1", status="failed", input={"instructions": "没存上"}, output={}
        )
        self.assertEqual(plan_state_mismatches([event], chart(instructions="")), [])

    def test_treatments_and_tests(self) -> None:
        item = treatment(frequency="每日1次")
        event = envelope(
            "treatments_issued",
            action="t-1",
            input={"items": [item]},
            output={"accepted": [{"index": 0, "item": item}], "rejected": []},
        )
        self.assertEqual(
            plan_state_mismatches([event], chart(treatments=[treatment(frequency="单次")]))[0]["field"], "frequency"
        )

        event = tests_ordered("test-alpha")
        snapshot = chart(tests=[test_item("test-beta")])
        mismatch = plan_state_mismatches([event], snapshot)[0]
        self.assertEqual(
            (mismatch["field"], mismatch["expected"], mismatch["actual"]), ("name", "test-alpha", "test-beta")
        )
        mismatch = plan_state_mismatches([event], chart(tests=[]))[0]
        self.assertEqual(
            (mismatch["field"], mismatch["expected"], mismatch["actual"]), ("tests[0]", "archived", "absent")
        )

    def test_malformed_snapshot_values_do_not_crash(self) -> None:
        snapshot = chart(prescriptions="not-a-list", diagnosis=None)
        self.assertEqual(len(plan_state_mismatches([issued(prescription())], snapshot)), 1)

    def test_huge_numbers_do_not_crash(self) -> None:
        mismatch = plan_state_mismatches(
            [issued(prescription(dose=10**400))], complete(prescriptions=[prescription(dose=1)])
        )[0]
        self.assertEqual(mismatch["field"], "dose")

    def test_dict_values_are_clipped_too(self) -> None:
        events = case_with(
            complete(prescriptions=[prescription(dose={"note": "x" * 1000})]),
            issued(prescription(dose={"note": "y"})),
        )
        mismatch = summarize(events)["cases"]["case-1"]["planStateMismatches"][0]
        self.assertEqual(mismatch["field"], "dose")
        self.assertEqual(len(mismatch["actual"]["note"]), 201)
        questions = summarize([envelope("question_asked", action="q-1", input={"question": {"note": "x" * 1000}})])
        question = questions["cases"]["case-1"]["questions"][0]["question"]
        self.assertEqual(len(question["note"]), 201)

    def test_long_values_are_clipped(self) -> None:
        mismatch = plan_state_mismatches(
            [issued(prescription(frequency="频" * 5000))], complete(prescriptions=[prescription()])
        )[0]
        self.assertEqual(len(mismatch["expected"]), 201)


class FailureEventTests(unittest.TestCase):
    def test_event_failures_carry_their_source(self) -> None:
        events = [
            envelope("catalog_search", action="c-1", status="failed", errorCode="RATE_LIMITED"),
            *valid_case(snapshot=complete()),
        ]
        summary = summarize(events)
        failure = summary["cases"]["case-1"]["failures"][0]
        self.assertEqual(
            (failure["failureId"], failure["source"], failure["reason"]), ("E10", "error_code", "RATE_LIMITED")
        )
        self.assertEqual(summary["failureCounts"], {"E10": 1})

    def test_tagged_failure(self) -> None:
        events = [envelope("chart_read", action="c-1", failureId="E02"), *valid_case(snapshot=complete())]
        failure = summarize(events)["cases"]["case-1"]["failures"][0]
        self.assertEqual(
            (failure["failureId"], failure["source"], failure["reason"]), ("E02", "tagged", "tagged by harness")
        )

    def test_unknown_tag_does_not_pretend_to_be_a_tag(self) -> None:
        events = [
            envelope("chart_read", action="c-1", failureId="E99", status="failed", errorCode="RATE_LIMITED"),
            *valid_case(snapshot=complete()),
        ]
        failure = summarize(events)["cases"]["case-1"]["failures"][0]
        self.assertEqual((failure["failureId"], failure["source"]), ("E10", "error_code"))

    def test_content_classification_names_the_keyword(self) -> None:
        event = envelope("custom_tool", action="c-1", status="failed", output={"error": "Stale ref, element detached"})
        failure = summarize([event, *valid_case(snapshot=complete())])["cases"]["case-1"]["failures"][0]
        self.assertEqual(
            (failure["failureId"], failure["source"], failure["reason"]),
            ("E01", "content", "matched 'stale' in output.error"),
        )

    def test_failures_are_listed_in_time_order(self) -> None:
        later = envelope(
            "catalog_search", action="c-1", status="failed", errorCode="RATE_LIMITED", ts="2026-01-01T00:00:00.500Z"
        )
        earlier = envelope("catalog_search", action="c-2", status="failed", errorCode="CATALOG_NOT_FOUND")
        summary = summarize([later, earlier, *valid_case(snapshot=complete())])
        self.assertEqual(codes([later, earlier, *valid_case(snapshot=complete())]), ["E08", "E10"])
        self.assertEqual(summary["failureCounts"], {"E08": 1, "E10": 1})


class TimestampAndDurationTests(unittest.TestCase):
    def test_numeric_strings_compare_exactly(self) -> None:
        events = case_with(complete(prescriptions=[prescription(dose="2")]), issued(prescription(dose="2.00")))
        self.assertEqual(summarize(events)["failureCounts"], {})

    def test_false_duration_is_not_a_zero_duration(self) -> None:
        summary = summarize([envelope("chart_read", durationMs=False)])
        self.assertEqual(summary["schemaCompleteness"]["zeroDurationRate"], 0.0)

    def test_a_non_string_timestamp_stays_reportable(self) -> None:
        from clinic_eval.report import render

        events = [issued(prescription(dose=3)), *valid_case(snapshot=complete(prescriptions=[prescription(dose=2)]))]
        events[0]["ts"] = 42
        summary = summarize(events)
        self.assertIsNone(summary["cases"]["case-1"]["planStateMismatches"][0]["ts"])
        self.assertIn("临床问诊 Agent 评测复盘", render(summary))


class NumericFieldTests(unittest.TestCase):
    def test_text_fields_are_not_compared_as_numbers(self) -> None:
        events = case_with(complete(instructions="1000"), instructions("1e3"))
        self.assertTrue(summarize(events)["cases"]["case-1"]["planStateMismatches"])

    def test_an_invisible_question_is_not_counted(self) -> None:
        invisible = envelope("question_asked", action="q-1", input={"question": "\u200b"}, output={"reply": "x"})
        events = [invisible, *valid_case(snapshot=complete())[1:]]
        summary = summarize(events)
        self.assertEqual(summary["cases"]["case-1"]["questionCount"], 0)
        self.assertIn("E12", summary["failureCounts"])

    def test_a_name_is_not_a_number(self) -> None:
        events = case_with(complete(tests=[test_item("1")]), tests_ordered("001"))
        self.assertTrue(summarize(events)["cases"]["case-1"]["planStateMismatches"])


if __name__ == "__main__":
    unittest.main()
