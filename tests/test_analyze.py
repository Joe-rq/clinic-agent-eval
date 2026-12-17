from __future__ import annotations

import unittest

from clinic_eval.analyze import plan_state_mismatches, summarize
from helpers import case_with, chart, complete, envelope, issued, prescription, treatment, ts, valid_case


def codes(events: list[dict]) -> list[str]:
    return [failure["failureId"] for failure in summarize(events)["cases"]["case-1"]["failures"]]


def instructions(text: str) -> dict:
    return envelope(
        "instructions_saved", action=f"i-{text}", input={"instructions": text}, output={"instructions": text}
    )


class SummarizeTests(unittest.TestCase):
    def test_case_state_comes_from_the_snapshot(self) -> None:
        snapshot = complete(
            tests=[
                {"name": "test-alpha", "status": "resulted", "result": "ok"},
                {"name": "test-beta", "status": "pending", "result": None},
            ],
            diagnosis=[{"name": "dx-alpha", "certainty": "confirmed"}],
            instructions="多饮水",
        )
        summary = summarize(valid_case(snapshot=snapshot))
        case = summary["cases"]["case-1"]
        self.assertTrue(case["hasSnapshot"])
        self.assertTrue(case["submitted"])
        self.assertEqual(case["testsOrdered"], 2)
        self.assertEqual(case["testsResulted"], 1)
        self.assertEqual(case["diagnosis"], ["dx-alpha"])
        self.assertEqual(case["prescriptionCount"], 0)
        self.assertEqual(case["instructionsLength"], 3)
        self.assertEqual(case["finalState"], snapshot)
        self.assertEqual(case["failures"], [])
        self.assertEqual(summary["failureCounts"], {})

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

    def test_cases_keep_first_appearance_order(self) -> None:
        events = [*valid_case("b"), *valid_case("a", snapshot=complete())]
        for index, event in enumerate(events):
            event["caseId"] = "case-2" if index < 3 else "case-1"
        summary = summarize(events)
        self.assertEqual(list(summary["cases"]), ["case-2", "case-1"])
        self.assertEqual(summary["caseCount"], 2)

    def test_questions_are_collected(self) -> None:
        events = [
            envelope("question_asked", action="q-1", input={"question": "多久了？"}),
            envelope("question_asked", action="q-2", input={"question": "有过敏吗？"}),
            *valid_case(snapshot=complete())[1:],
        ]
        case = summarize(events)["cases"]["case-1"]
        self.assertEqual(case["questionCount"], 2)
        self.assertEqual(case["eventCount"], 4)
        self.assertEqual([question["text"] for question in case["questions"]], ["多久了？", "有过敏吗？"])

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
        self.assertEqual(gap["seconds"], 91.0)
        self.assertEqual((gap["fromTool"], gap["toTool"]), ("tests_ordered", "results_read"))
        self.assertEqual(case["spanSeconds"], 161.0)
        self.assertEqual((case["firstTs"][:19], case["lastTs"][:19]), ("2026-01-01T00:00:00", "2026-01-01T00:02:41"))


class AuditTests(unittest.TestCase):
    def test_submitted_without_snapshot_is_e09(self) -> None:
        events = [envelope("question_asked", action="q-1"), *valid_case()[2:]]
        summary = summarize(events)
        case = summary["cases"]["case-1"]
        self.assertEqual(codes(events), ["E09"])
        self.assertEqual((case["failures"][0]["tool"], case["failures"][0]["inferred"]), ("case_submitted", True))
        self.assertEqual(summary["failureCounts"], {"E09": 1})
        self.assertFalse(case["hasSnapshot"])

    def test_missing_required_information_is_e12(self) -> None:
        events = [envelope("chart_snapshot", action="s-1", output=chart()), envelope("case_submitted", action="p-1")]
        case = summarize(events)["cases"]["case-1"]
        self.assertEqual(codes(events), ["E12"])
        self.assertEqual(
            (case["failures"][0]["tool"], case["failures"][0]["reason"]),
            ("chart_snapshot", "no interview questions; allergy empty; chiefComplaint empty; history empty"),
        )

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

        events.insert(1, envelope("tests_ordered", action="o-1", status="failed", errorCode="TIME_BUDGET_EXHAUSTED"))
        self.assertEqual(codes(events), ["E14"])

    def test_unsubmitted_case_with_exhausted_budget_is_not_audited(self) -> None:
        events = [
            envelope("question_asked", action="q-1"),
            envelope("chart_snapshot", action="s-1", output=complete(timeBudgetExhausted=True)),
        ]
        case = summarize(events)["cases"]["case-1"]
        self.assertTrue(case["timeBudgetExhausted"])
        self.assertEqual(case["failures"], [])


class PlanStateMismatchTests(unittest.TestCase):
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

    def test_clinic_derived_fields_are_not_compared(self) -> None:
        row = prescription()
        archived = prescription(quantity=99, quantityUnit="箱", doseUnit="粒")
        self.assertEqual(plan_state_mismatches([issued(row)], complete(prescriptions=[archived])), [])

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

    def test_out_of_range_and_non_object_rows_are_skipped(self) -> None:
        event = envelope(
            "prescriptions_issued",
            action="rx-1",
            input={"rows": ["garbage"]},
            output={"accepted": [{"index": 0, "row": {}}, {"index": 3, "row": {}}], "rejected": []},
        )
        self.assertEqual(plan_state_mismatches([event], complete(prescriptions=[])), [])

    def test_missing_archived_row(self) -> None:
        mismatch = plan_state_mismatches([issued(prescription())], complete(prescriptions=[]))[0]
        self.assertEqual(
            (mismatch["field"], mismatch["expected"], mismatch["actual"]),
            ("prescriptions", "an archived row", "missing"),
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

        event = envelope(
            "tests_ordered",
            action="o-1",
            input={"names": ["test-alpha"]},
            output={"accepted": [{"index": 0, "name": "test-alpha"}], "rejected": []},
        )
        snapshot = chart(tests=[{"name": "test-beta", "status": "resulted", "result": "ok"}])
        mismatch = plan_state_mismatches([event], snapshot)[0]
        self.assertEqual(
            (mismatch["field"], mismatch["expected"], mismatch["actual"]), ("name", "test-alpha", "test-beta")
        )
        mismatch = plan_state_mismatches([event], chart(tests=[]))[0]
        self.assertEqual((mismatch["field"], mismatch["actual"]), ("tests", "missing"))

    def test_malformed_snapshot_values_do_not_crash(self) -> None:
        snapshot = chart(prescriptions="not-a-list", diagnosis=None)
        self.assertEqual(len(plan_state_mismatches([issued(prescription())], snapshot)), 1)


class FailureEventTests(unittest.TestCase):
    def test_event_failures_carry_their_source(self) -> None:
        events = [
            envelope("catalog_search", action="c-1", status="failed", errorCode="RATE_LIMITED"),
            *valid_case(snapshot=complete()),
        ]
        summary = summarize(events)
        failure = summary["cases"]["case-1"]["failures"][0]
        self.assertEqual((failure["failureId"], failure["inferred"], failure["reason"]), ("E10", True, "RATE_LIMITED"))
        self.assertEqual(summary["failureCounts"], {"E10": 1})

    def test_tagged_failure_is_not_marked_inferred(self) -> None:
        events = [envelope("chart_read", action="c-1", failureId="E02"), *valid_case(snapshot=complete())]
        failure = summarize(events)["cases"]["case-1"]["failures"][0]
        self.assertEqual(
            (failure["failureId"], failure["inferred"], failure["reason"]), ("E02", False, "tagged by harness")
        )

    def test_unknown_tag_does_not_pretend_to_be_a_tag(self) -> None:
        events = [
            envelope("chart_read", action="c-1", failureId="E99", status="failed", errorCode="RATE_LIMITED"),
            *valid_case(snapshot=complete()),
        ]
        failure = summarize(events)["cases"]["case-1"]["failures"][0]
        self.assertEqual((failure["failureId"], failure["inferred"], failure["reason"]), ("E10", True, "RATE_LIMITED"))

    def test_content_classification_names_the_keyword(self) -> None:
        event = envelope("custom_tool", action="c-1", status="failed", output={"error": "Stale ref, element detached"})
        events = [event, *valid_case(snapshot=complete())]
        failure = summarize(events)["cases"]["case-1"]["failures"][0]
        self.assertEqual((failure["failureId"], failure["reason"]), ("E01", "matched 'stale' in output.error"))


if __name__ == "__main__":
    unittest.main()
