from __future__ import annotations

import unittest

from helpers import chart, envelope, prescription, treatment, ts, valid_case

from clinic_eval.analyze import plan_state_mismatches, summarize


def issued(**overrides) -> dict:
    row = prescription()
    row.update(overrides)
    return envelope(
        "prescriptions_issued",
        action="rx-1",
        input={"rows": [row]},
        output={"accepted": [{"index": 0, "row": row}], "rejected": []},
    )


def snapshot_with(prescriptions: list[dict] | None = None, **overrides) -> dict:
    """A snapshot whose interview fields are complete, so no E12 audit fires."""
    snapshot = chart(
        chiefComplaint="咳嗽两天",
        history="两天前开始咳嗽",
        allergy="否认药物过敏史",
        prescriptions=prescriptions if prescriptions is not None else [prescription()],
    )
    snapshot.update(overrides)
    return snapshot


def case_with(snapshot: dict, *before: dict) -> list[dict]:
    """A submitted case with one question, then ``before``, then snapshot and submission."""
    question = envelope("question_asked", action="q-1", input={"question": "多久了？"})
    return [question, *before, *valid_case(snapshot=snapshot)[1:]]


class SummarizeTests(unittest.TestCase):
    def test_case_state_comes_from_the_snapshot(self) -> None:
        snapshot = snapshot_with(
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
        self.assertEqual(case["prescriptionCount"], 1)
        self.assertEqual(case["instructionsLength"], 3)
        self.assertEqual(case["finalState"], snapshot)
        self.assertEqual(case["failures"], [])
        self.assertEqual(summary["failureCounts"], {})

    def test_run_level_events_are_not_cases(self) -> None:
        summary = summarize([envelope("run_started", case_id=None), *valid_case(snapshot=snapshot_with())])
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
            *valid_case(snapshot=snapshot_with()),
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
        events = [*valid_case("b"), *valid_case("a", snapshot=snapshot_with())]
        for index, event in enumerate(events):
            event["caseId"] = "case-2" if index < 3 else "case-1"
        summary = summarize(events)
        self.assertEqual(list(summary["cases"]), ["case-2", "case-1"])
        self.assertEqual(summary["caseCount"], 2)

    def test_questions_are_collected(self) -> None:
        events = [
            envelope("question_asked", action="q-1", input={"question": "多久了？"}),
            envelope("question_asked", action="q-2", input={"question": "有过敏吗？"}),
            *valid_case(snapshot=snapshot_with())[1:],
        ]
        case = summarize(events)["cases"]["case-1"]
        self.assertEqual(case["questionCount"], 2)
        self.assertEqual([question["text"] for question in case["questions"]], ["多久了？", "有过敏吗？"])

    def test_gaps_of_sixty_seconds_and_more(self) -> None:
        events = [
            envelope("question_asked", action="q-1", ts=ts(0)),
            envelope("tests_ordered", action="o-1", ts=ts(59)),
            envelope("results_read", action="r-1", ts=ts(150)),
            envelope("chart_snapshot", action="s-1", ts=ts(160), output=snapshot_with()),
            envelope("case_submitted", action="p-1", ts=ts(161)),
        ]
        case = summarize(events)["cases"]["case-1"]
        self.assertEqual(len(case["gapsGe60s"]), 1)
        gap = case["gapsGe60s"][0]
        self.assertEqual(gap["seconds"], 91.0)
        self.assertEqual((gap["fromTool"], gap["toTool"]), ("tests_ordered", "results_read"))
        self.assertEqual(case["spanSeconds"], 161.0)
        self.assertEqual((case["firstTs"][:19], case["lastTs"][:19]), ("2026-01-01T00:00:00", "2026-01-01T00:02:41"))

    def test_budget_exhausted_submission(self) -> None:
        events = valid_case(snapshot=chart(timeBudgetExhausted=True, remainingSeconds=0))
        events[-1]["output"] = {"timeBudgetExhausted": True, "remainingSeconds": 0}
        case = summarize(events)["cases"]["case-1"]
        self.assertTrue(case["timeBudgetExhausted"])
        self.assertEqual(case["remainingSecondsAtSubmit"], 0)


class AuditTests(unittest.TestCase):
    def codes(self, events: list[dict]) -> list[str]:
        return [failure["failureId"] for failure in summarize(events)["cases"]["case-1"]["failures"]]

    def test_submitted_without_snapshot_is_e09(self) -> None:
        events = valid_case(snapshot=snapshot_with())[0:1] + valid_case()[2:]
        self.assertEqual(self.codes(events), ["E09"])
        self.assertEqual(summarize(events)["failureCounts"], {"E09": 1})
        self.assertFalse(summarize(events)["cases"]["case-1"]["hasSnapshot"])

    def test_missing_required_information_is_e12(self) -> None:
        events = [envelope("chart_snapshot", action="s-1", output=chart()), envelope("case_submitted", action="p-1")]
        case = summarize(events)["cases"]["case-1"]
        self.assertEqual([failure["failureId"] for failure in case["failures"]], ["E12"])
        self.assertIn(
            "no interview questions; allergy field empty; chiefComplaint empty; history empty",
            case["failures"][0]["reason"],
        )

    def test_unsubmitted_incomplete_case_is_not_audited(self) -> None:
        self.assertEqual(self.codes([envelope("chart_snapshot", action="s-1", output=chart())]), [])


class PlanStateMismatchTests(unittest.TestCase):
    def test_archived_row_drift_is_e13(self) -> None:
        events = case_with(snapshot_with([prescription(frequency="每日2次")]), issued(frequency="每日3次"))
        case = summarize(events)["cases"]["case-1"]
        self.assertEqual([failure["failureId"] for failure in case["failures"]], ["E13"])
        mismatch = case["planStateMismatches"][0]
        self.assertEqual(
            (mismatch["tool"], mismatch["field"], mismatch["expected"], mismatch["actual"], mismatch["row"]),
            ("prescriptions_issued", "frequency", "每日3次", "每日2次", 0),
        )
        self.assertIn("frequency (row 0): planned '每日3次', archived '每日2次'", case["failures"][0]["reason"])

    def test_numeric_equivalence_is_not_a_mismatch(self) -> None:
        events = case_with(snapshot_with([prescription(dose=2)]), issued(dose="2"))
        self.assertEqual(summarize(events)["failureCounts"], {})

    def test_dose_with_unit_against_bare_number_is_a_mismatch(self) -> None:
        mismatch = plan_state_mismatches([issued(dose="2片")], snapshot_with([prescription(dose=2)]))[0]
        self.assertEqual(mismatch["field"], "dose")

    def test_rejected_rows_are_not_compared(self) -> None:
        row = prescription(medication="med-beta")
        event = envelope(
            "prescriptions_issued",
            action="rx-1",
            input={"rows": [row]},
            output={"accepted": [], "rejected": [{"index": 0, "row": row, "reason": "unknown"}]},
        )
        self.assertEqual(plan_state_mismatches([event], snapshot_with([])), [])

    def test_rows_are_aligned_by_accepted_order(self) -> None:
        first, second, third = (
            prescription(medication="med-alpha"),
            prescription(medication="med-beta"),
            prescription(medication="med-gamma"),
        )
        event = envelope(
            "prescriptions_issued",
            action="rx-1",
            input={"rows": [first, second, third]},
            output={
                "accepted": [{"index": 0, "row": first}, {"index": 2, "row": third}],
                "rejected": [{"index": 1, "row": second, "reason": "unknown"}],
            },
        )
        self.assertEqual(plan_state_mismatches([event], snapshot_with([first, third])), [])
        mismatch = plan_state_mismatches([event], snapshot_with([first, prescription(medication="med-delta")]))[0]
        self.assertEqual(
            (mismatch["field"], mismatch["expected"], mismatch["actual"], mismatch["row"]),
            ("medication", "med-gamma", "med-delta", 1),
        )

    def test_out_of_range_accepted_index_is_skipped(self) -> None:
        event = envelope(
            "prescriptions_issued",
            action="rx-1",
            input={"rows": []},
            output={"accepted": [{"index": 3, "row": {}}], "rejected": []},
        )
        self.assertEqual(plan_state_mismatches([event], snapshot_with([])), [])

    def test_missing_archived_row(self) -> None:
        mismatch = plan_state_mismatches([issued()], snapshot_with([]))[0]
        self.assertEqual(
            (mismatch["field"], mismatch["expected"], mismatch["actual"]),
            ("prescriptions", "an archived row", "missing"),
        )

    def test_last_write_wins_for_replacing_tools(self) -> None:
        events = [
            envelope("instructions_saved", action="i-1", input={"text": "初稿"}, output={"instructions": "初稿"}),
            envelope("instructions_saved", action="i-2", input={"text": "定稿"}, output={"instructions": "定稿"}),
            envelope("diagnosis_saved", action="d-1", input={"items": [{"name": "dx-old"}]}, output={"diagnosis": []}),
            envelope("diagnosis_saved", action="d-2", input={"items": [{"name": "dx-new"}]}, output={"diagnosis": []}),
        ]
        snapshot = chart(instructions="定稿", diagnosis=[{"name": "dx-new", "certainty": "confirmed"}])
        self.assertEqual(plan_state_mismatches(events, snapshot), [])
        snapshot = chart(instructions="初稿", diagnosis=[{"name": "dx-old", "certainty": "confirmed"}])
        fields = sorted(mismatch["field"] for mismatch in plan_state_mismatches(events, snapshot))
        self.assertEqual(fields, ["diagnosis", "instructions"])

    def test_failed_writes_are_ignored(self) -> None:
        event = envelope("instructions_saved", action="i-1", status="failed", input={"text": "没存上"}, output={})
        self.assertEqual(plan_state_mismatches([event], chart(instructions="")), [])

    def test_treatments_and_tests(self) -> None:
        item = treatment(frequency="每日1次")
        event = envelope(
            "treatments_issued",
            action="t-1",
            input={"items": [item]},
            output={"accepted": [{"index": 0, "item": item}], "rejected": []},
        )
        snapshot = chart(treatments=[treatment(frequency="单次")])
        self.assertEqual(plan_state_mismatches([event], snapshot)[0]["field"], "frequency")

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

    def test_malformed_snapshot_values_do_not_crash(self) -> None:
        snapshot = chart(prescriptions="not-a-list", diagnosis=None)
        self.assertEqual(len(plan_state_mismatches([issued()], snapshot)), 1)


class FailureEventTests(unittest.TestCase):
    def test_event_failures_are_counted_with_a_reason(self) -> None:
        events = [
            envelope("catalog_search", action="c-1", status="failed", errorCode="RATE_LIMITED"),
            *valid_case(snapshot=snapshot_with()),
        ]
        summary = summarize(events)
        failure = summary["cases"]["case-1"]["failures"][0]
        self.assertEqual((failure["failureId"], failure["inferred"], failure["reason"]), ("E10", True, "RATE_LIMITED"))
        self.assertEqual(summary["failureCounts"], {"E10": 1})

    def test_tagged_failure_is_not_marked_inferred(self) -> None:
        events = [envelope("chart_read", action="c-1", failureId="E02"), *valid_case(snapshot=snapshot_with())]
        failure = summarize(events)["cases"]["case-1"]["failures"][0]
        self.assertEqual(
            (failure["failureId"], failure["inferred"], failure["reason"]), ("E02", False, "tagged by harness")
        )


if __name__ == "__main__":
    unittest.main()
