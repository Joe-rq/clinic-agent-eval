from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from clinic_eval.clinic import Session
from clinic_eval.common import load_jsonl
from clinic_eval.validate import validate
from helpers import EMAIL_LIKE, make_case


class FakeClock:
    """A clock the test moves by hand."""

    def __init__(self) -> None:
        self.moment = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.moment

    def advance(self, seconds: float) -> None:
        self.moment += timedelta(seconds=seconds)


def tools(events: list[dict]) -> list[str]:
    return [event["tool"] for event in events]


def snapshot_of(events: list[dict]) -> dict:
    return [event for event in events if event["tool"] == "chart_snapshot"][0]["output"]


class SessionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()
        self.session = Session(make_case(), run_id="run-test", clock=self.clock)

    def test_a_new_session_records_run_started(self) -> None:
        events = self.session.events
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual((event["tool"], event["caseId"], event["status"]), ("run_started", None, "success"))
        self.assertEqual(event["runId"], "run-test")
        self.assertEqual(event["input"]["caseId"], "case-demo")
        self.assertEqual(validate(events)[0], [])

    def test_chart_read_returns_the_starting_chart(self) -> None:
        response = self.session.invoke("list_chart", {})
        output = response["output"]
        self.assertEqual(output["chiefComplaint"], "咳嗽两天")
        self.assertEqual(output["allergy"], "否认药物过敏史")
        self.assertEqual(output["tests"], [])
        self.assertEqual(output["remainingSeconds"], 600.0)
        self.assertIs(output["timeBudgetExhausted"], False)

    def test_questions_match_the_patient_script_or_fall_back(self) -> None:
        matched = self.session.invoke("ask_patient", {"question": "咳了多久了？"})
        self.assertEqual(matched["output"], {"reply": "咳了两天。", "topic": "cough"})
        missed = self.session.invoke("ask_patient", {"question": "今天天气如何"})
        self.assertEqual(missed["output"], {"reply": "我不太清楚。", "topic": None})
        bad = self.session.invoke("ask_patient", {"question": "  "})
        self.assertEqual((bad["status"], bad["errorCode"]), ("failed", "INVALID_INPUT"))

    def test_catalog_search_filters_by_kind_and_query(self) -> None:
        found = self.session.invoke("search_catalog", {"kind": "tests", "query": "cbc"})
        self.assertEqual([item["name"] for item in found["output"]["items"]], ["test-alpha"])
        bad = self.session.invoke("search_catalog", {"kind": "mystery", "query": ""})
        self.assertEqual((bad["status"], bad["errorCode"]), ("failed", "INVALID_INPUT"))

    def test_test_results_wait_for_their_delay(self) -> None:
        ordered = self.session.invoke("order_test", {"names": ["test-alpha", "test-missing", "test-alpha"]})
        self.assertEqual(ordered["status"], "partial")
        self.assertEqual(ordered["output"]["accepted"], [{"index": 0, "name": "test-alpha"}])
        self.assertEqual(
            ordered["output"]["rejected"],
            [{"index": 1, "reason": "unknown test"}, {"index": 2, "reason": "already ordered"}],
        )
        pending = self.session.invoke("read_results", {})
        self.assertEqual(pending["output"], {"status": "pending", "results": [], "pending": ["test-alpha"]})
        self.clock.advance(1.9)
        still = self.session.invoke("read_results", {})
        self.assertEqual(still["output"]["status"], "pending")
        self.clock.advance(0.2)
        ready = self.session.invoke("read_results", {})
        self.assertEqual(ready["output"]["status"], "ready")
        self.assertEqual(ready["output"]["results"], [{"name": "test-alpha", "result": "未见异常"}])
        self.assertEqual(ready["output"]["pending"], [])

    def test_ordering_only_unknown_tests_is_a_failed_event(self) -> None:
        response = self.session.invoke("order_test", {"names": ["test-missing"]})
        self.assertEqual((response["status"], response["errorCode"]), ("failed", "ALL_REJECTED"))
        self.assertEqual(response["output"]["accepted"], [])
        self.assertEqual(validate(self.session.events)[0], [])

    def test_diagnosis_replaces_the_whole_field_and_rejects_unknown_names(self) -> None:
        saved = self.session.invoke("save_diagnosis", {"items": [{"name": "dx-alpha", "certainty": "confirmed"}]})
        self.assertEqual(saved["status"], "success")
        self.assertEqual(saved["output"]["diagnosis"], [{"name": "dx-alpha", "certainty": "confirmed"}])
        bad = self.session.invoke("save_diagnosis", {"items": [{"name": "dx-beta", "certainty": "confirmed"}]})
        self.assertEqual((bad["status"], bad["errorCode"]), ("failed", "INVALID_DIAGNOSIS"))
        cleared = self.session.invoke("save_diagnosis", {"items": []})
        self.assertEqual(cleared["output"]["diagnosis"], [])
        self.assertEqual(validate(self.session.events)[0], [])

    def test_prescriptions_derive_unit_and_quantity(self) -> None:
        response = self.session.invoke(
            "prescribe",
            {"rows": [{"medication": "med-alpha", "dose": 2, "frequency": "每日2次", "days": 3}]},
        )
        self.assertEqual(response["status"], "success")
        row = response["output"]["accepted"][0]["row"]
        self.assertEqual(row["doseUnit"], "片")
        self.assertEqual(row["quantityUnit"], "盒")
        self.assertEqual(row["quantity"], 2)
        self.assertEqual(row["route"], "口服")
        self.assertEqual(validate(self.session.events)[0], [])

    def test_bad_prescription_rows_are_rejected_one_by_one(self) -> None:
        response = self.session.invoke(
            "prescribe",
            {
                "rows": [
                    {"medication": "med-missing", "dose": 1, "days": 1},
                    {"medication": "med-alpha", "dose": 0, "days": 1},
                    {"medication": "med-alpha", "dose": 1, "days": 0},
                    "not an object",
                ]
            },
        )
        self.assertEqual((response["status"], response["errorCode"]), ("failed", "ALL_REJECTED"))
        reasons = [item["reason"] for item in response["output"]["rejected"]]
        self.assertEqual(reasons, ["unknown medication", "invalid dose", "invalid days", "row must be an object"])

    def test_treatments_and_instructions(self) -> None:
        treat = self.session.invoke("treat", {"items": [{"name": "proc-alpha", "frequency": "每日1次", "total": 3}]})
        self.assertEqual(treat["status"], "success")
        self.assertEqual(treat["output"]["accepted"][0]["row"]["total"], 3)
        bad = self.session.invoke("treat", {"items": [{"name": "proc-missing", "frequency": "x", "total": 1}]})
        self.assertEqual(bad["errorCode"], "ALL_REJECTED")
        text = self.session.invoke("save_instructions", {"instructions": "多饮水，按时复诊"})
        self.assertEqual(text["output"]["instructions"], "多饮水，按时复诊")
        bad_text = self.session.invoke("save_instructions", {"instructions": 5})
        self.assertEqual((bad_text["status"], bad_text["errorCode"]), ("failed", "INVALID_INPUT"))

    def test_submit_writes_snapshot_then_submission_then_run_completed(self) -> None:
        self.session.invoke("question_asked", {"question": "咳了多久？"})
        self.session.invoke("save_diagnosis", {"items": [{"name": "dx-alpha", "certainty": "confirmed"}]})
        self.clock.advance(5)
        response = self.session.invoke("submit", {})
        self.assertEqual(response["status"], "success")
        self.assertEqual(response["output"], {"timeBudgetExhausted": False, "remainingSeconds": 595.0})
        events = self.session.events
        self.assertEqual(tools(events)[-3:], ["chart_snapshot", "case_submitted", "run_completed"])
        snapshot = snapshot_of(events)
        self.assertEqual(snapshot["diagnosis"], [{"name": "dx-alpha", "certainty": "confirmed"}])
        self.assertEqual(snapshot["remainingSeconds"], 595.0)
        self.assertIs(snapshot["timeBudgetExhausted"], False)
        self.assertEqual(validate(events)[0], [])
        self.assertTrue(self.session.submitted)

    def test_calls_after_submit_are_refused_as_error_events(self) -> None:
        self.session.invoke("submit", {})
        refused = self.session.invoke("list_chart", {})
        self.assertEqual((refused["status"], refused["errorCode"]), ("failed", "CASE_SUBMITTED"))
        second = self.session.invoke("submit", {})
        self.assertEqual((second["status"], second["errorCode"]), ("failed", "CASE_SUBMITTED"))
        events = self.session.events
        self.assertEqual(events[-1]["tool"], "error")
        self.assertEqual(validate(events)[0], [])

    def test_budget_exhaustion_is_recorded_on_snapshot_and_submission(self) -> None:
        self.clock.advance(700)
        response = self.session.invoke("submit", {})
        self.assertEqual(response["output"], {"timeBudgetExhausted": True, "remainingSeconds": 0.0})
        snapshot = snapshot_of(self.session.events)
        self.assertEqual(snapshot["timeBudgetExhausted"], True)
        self.assertEqual(snapshot["remainingSeconds"], 0.0)
        self.assertEqual(validate(self.session.events)[0], [])

    def test_a_non_object_payload_and_unknown_action_neither_crash_nor_pass(self) -> None:
        bad = self.session.invoke("ask_patient", "not an object")
        self.assertEqual((bad["status"], bad["errorCode"]), ("failed", "INVALID_PAYLOAD"))
        before = len(self.session.events)
        unknown = self.session.invoke("chart_snapshot", {})
        self.assertEqual((unknown["status"], unknown["errorCode"]), ("failed", "UNKNOWN_TOOL"))
        self.assertEqual(len(self.session.events), before)
        self.assertEqual(validate(self.session.events)[0], [])

    def test_the_session_refuses_an_existing_trace_and_writes_every_event(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            trace = Path(tmp) / "trace.jsonl"
            session = Session(make_case(), run_id="run-file", trace_path=trace, clock=FakeClock())
            session.invoke("list_chart", {})
            session.invoke("submit", {})
            written = load_jsonl(trace)
            self.assertEqual(written, session.events)
            with self.assertRaises(ValueError):
                Session(make_case(), trace_path=trace, clock=FakeClock())


class ReviewFixTests(unittest.TestCase):
    def test_the_trace_path_is_normalized_before_the_existence_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            trace = Path(tmp) / "trace.jsonl"
            session = Session(make_case(), trace_path=Path(tmp) / "missing" / ".." / "trace.jsonl", clock=FakeClock())
            self.assertEqual([event["tool"] for event in session.events], ["run_started"])
            self.assertTrue(trace.exists())
            with self.assertRaisesRegex(ValueError, "already exists"):
                Session(make_case(), trace_path=trace, clock=FakeClock())

    def test_a_prescription_that_cannot_be_computed_is_rejected_not_raised(self) -> None:
        session = Session(make_case(), clock=FakeClock())
        response = session.invoke(
            "prescribe",
            {
                "rows": [
                    {"medication": "med-alpha", "dose": 1, "days": 1},
                    {"medication": "med-alpha", "dose": 1e308, "days": 2},
                ]
            },
        )
        self.assertEqual(response["status"], "partial")
        self.assertEqual([item["reason"] for item in response["output"]["rejected"]], ["invalid dose"])
        self.assertEqual(validate(session.events)[0], [])

    def test_quantity_is_an_exact_decimal_ceiling(self) -> None:
        session = Session(make_case(), clock=FakeClock())
        response = session.invoke(
            "prescribe", {"rows": [{"medication": "med-alpha", "dose": "10.000000001", "days": 1}]}
        )
        self.assertEqual(response["output"]["accepted"][0]["row"]["quantity"], 2)

    def test_zero_doses_per_day_is_rejected(self) -> None:
        session = Session(make_case(), clock=FakeClock())
        response = session.invoke(
            "prescribe",
            {"rows": [{"medication": "med-alpha", "dose": 1, "frequency": "每日0次", "days": 1}]},
        )
        self.assertEqual(response["errorCode"], "ALL_REJECTED")
        self.assertEqual(response["output"]["rejected"][0]["reason"], "invalid frequency")

    def test_payloads_with_private_fields_are_refused(self) -> None:
        session = Session(make_case(), clock=FakeClock())
        refused = session.invoke(
            "save_diagnosis",
            {"items": [{"name": "dx-alpha", "certainty": "confirmed"}], "patientName": "x"},
        )
        self.assertEqual((refused["status"], refused["errorCode"]), ("failed", "PRIVACY_REJECTED"))
        phone = session.invoke("ask_patient", {"question": "电话是 " + "138" + "00138000 吗"})
        self.assertEqual(phone["errorCode"], "PRIVACY_REJECTED")
        self.assertEqual(session.events[-1]["tool"], "error")
        self.assertEqual(validate(session.events)[0], [])

    def test_only_contract_fields_are_recorded(self) -> None:
        session = Session(make_case(), clock=FakeClock())
        session.invoke(
            "prescribe",
            {"rows": [{"medication": "med-alpha", "dose": 2, "days": 1, "note": "extra", "nested": {"a": 1}}]},
        )
        recorded = session.events[-1]["input"]["rows"][0]
        self.assertEqual(recorded, {"medication": "med-alpha", "dose": 2, "days": 1})

    def test_a_non_object_payload_after_submit_is_a_submitted_error(self) -> None:
        session = Session(make_case(), clock=FakeClock())
        session.invoke("submit", {})
        refused = session.invoke("ask_patient", [])
        self.assertEqual(refused["errorCode"], "CASE_SUBMITTED")
        self.assertEqual(session.events[-1]["tool"], "error")
        self.assertEqual(validate(session.events)[0], [])

    def test_a_refusal_after_submit_is_not_classified_as_e02(self) -> None:
        from clinic_eval.analyze import summarize

        session = Session(make_case(), clock=FakeClock())
        session.invoke("submit", {})
        session.invoke("list_chart", {})
        self.assertNotIn("E02", summarize(session.events)["failureCounts"])

    def test_order_test_rejects_bad_names_row_by_row(self) -> None:
        session = Session(make_case(), clock=FakeClock())
        partial = session.invoke("order_test", {"names": ["test-alpha", ""]})
        self.assertEqual(partial["status"], "partial")
        self.assertEqual(partial["output"]["rejected"], [{"index": 1, "reason": "invalid name"}])
        none = session.invoke("order_test", {"names": [None]})
        self.assertEqual((none["status"], none["errorCode"]), ("failed", "ALL_REJECTED"))
        self.assertEqual(validate(session.events)[0], [])

    def test_results_are_ready_at_the_exact_delay(self) -> None:
        clock = FakeClock()
        session = Session(make_case(results={"test-alpha": {"text": "未见异常", "delayMs": 200}}), clock=clock)
        clock.advance(0.1)
        session.invoke("order_test", {"names": ["test-alpha"]})
        clock.advance(0.2)
        response = session.invoke("read_results", {})
        self.assertEqual(response["output"]["status"], "ready")

    def test_a_tiny_remaining_budget_is_not_zero(self) -> None:
        clock = FakeClock()
        session = Session(make_case(), budget_seconds=0.04, clock=clock)
        clock.advance(0.0399)
        response = session.invoke("submit", {})
        self.assertEqual(response["output"], {"timeBudgetExhausted": False, "remainingSeconds": 0.0001})

    def test_the_budget_exhausts_when_it_reaches_zero(self) -> None:
        clock = FakeClock()
        session = Session(make_case(), budget_seconds=0.04, clock=clock)
        clock.advance(0.04)
        response = session.invoke("submit", {})
        self.assertEqual(response["output"], {"timeBudgetExhausted": True, "remainingSeconds": 0.0})

    def test_results_wait_for_the_rounded_up_delay(self) -> None:
        clock = FakeClock()
        session = Session(make_case(results={"test-alpha": {"text": "x", "delayMs": 1.0004}}), clock=clock)
        session.invoke("order_test", {"names": ["test-alpha"]})
        clock.advance(0.001)
        self.assertEqual(session.invoke("read_results", {})["output"]["status"], "pending")
        clock.advance(0.000001)
        self.assertEqual(session.invoke("read_results", {})["output"]["status"], "ready")

    def test_a_huge_delay_stays_pending_without_overflow(self) -> None:
        clock = FakeClock()
        session = Session(make_case(results={"test-alpha": {"text": "x", "delayMs": 1e20}}), clock=clock)
        session.invoke("order_test", {"names": ["test-alpha"]})
        self.assertEqual(session.invoke("read_results", {})["output"]["status"], "pending")

    def test_decimal_precision_keeps_exact_quantity(self) -> None:
        session = Session(make_case(), clock=FakeClock())
        precise = session.invoke(
            "prescribe", {"rows": [{"medication": "med-alpha", "dose": "10.0000000000000000000000000001", "days": 1}]}
        )
        self.assertEqual(precise["output"]["accepted"][0]["row"]["quantity"], 2)
        oversized = session.invoke(
            "prescribe", {"rows": [{"medication": "med-alpha", "dose": "1000000.00000000001", "days": 1}]}
        )
        self.assertEqual(oversized["output"]["rejected"][0]["reason"], "invalid dose")

    def test_a_budget_or_case_number_with_private_content_is_refused(self) -> None:
        from helpers import PHONE_LIKE

        with self.assertRaises(ValueError):
            Session(make_case(), budget_seconds=float("600." + "1312" + "3456789"), clock=FakeClock())
        with self.assertRaises(ValueError):
            Session(make_case(), budget_seconds=int(PHONE_LIKE), clock=FakeClock())
        with self.assertRaises(ValueError):
            make_case(timeBudgetSeconds=int(PHONE_LIKE))

    def test_storage_errors_on_any_branch_are_contained_and_numbers_resume(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            trace = Path(tmp) / "trace.jsonl"
            session = Session(make_case(), trace_path=trace, clock=FakeClock())
            phone_question = {"question": "电话是 " + "138" + "00138000 吗"}
            with mock.patch("clinic_eval.clinic.os.replace", side_effect=OSError("disk full")):
                for action, payload in (
                    ("ask_patient", []),
                    ("ask_patient", phone_question),
                    ("list_chart", {}),
                ):
                    self.assertEqual(session.invoke(action, payload)["errorCode"], "STORAGE_ERROR")
            self.assertEqual(len(session.events), 1)
            response = session.invoke("list_chart", {})
            self.assertEqual(response["status"], "success")
            self.assertEqual(session.events[-1]["actionId"], "a-0002")

    def test_a_swapped_trace_path_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            trace = Path(tmp) / "trace.jsonl"
            victim = Path(tmp) / "victim.txt"
            victim.write_text("keep", encoding="utf-8")
            session = Session(make_case(), trace_path=trace, clock=FakeClock())
            trace.unlink()
            os.symlink(victim, trace)
            self.assertEqual(session.invoke("list_chart", {})["errorCode"], "STORAGE_ERROR")
            self.assertEqual(victim.read_text(encoding="utf-8"), "keep")
            self.assertEqual(len(session.events), 1)

    def test_submit_reserves_room_for_three_events(self) -> None:
        with mock.patch("clinic_eval.clinic.MAX_EVENTS", 4):
            session = Session(make_case(), clock=FakeClock())
            session.invoke("list_chart", {})
            session.invoke("list_chart", {})
            self.assertEqual(session.invoke("submit", {})["errorCode"], "SESSION_LIMIT")
            self.assertEqual(len(session.events), 3)
            self.assertEqual(session.invoke("list_chart", {})["status"], "success")
            self.assertEqual(session.invoke("list_chart", {})["errorCode"], "SESSION_LIMIT")

    def test_a_non_finite_number_in_a_direct_call_does_not_break_the_trace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            trace = Path(tmp) / "trace.jsonl"
            session = Session(make_case(), trace_path=trace, clock=FakeClock())
            response = session.invoke(
                "prescribe",
                {
                    "rows": [
                        {"medication": "med-alpha", "dose": 2, "days": 1},
                        {"medication": "med-alpha", "dose": float("nan"), "days": 1},
                    ]
                },
            )
            self.assertEqual(response["status"], "partial")
            self.assertEqual(len(load_jsonl(trace)), 2)
            self.assertEqual(validate(session.events)[0], [])

    def test_an_invisible_question_is_refused(self) -> None:
        session = Session(make_case(), clock=FakeClock())
        for text in ("\u200b", "\u0000", "\ufeff"):
            with self.subTest(text=repr(text)):
                response = session.invoke("ask_patient", {"question": text})
                self.assertEqual(response["errorCode"], "INVALID_INPUT")
        self.assertEqual(validate(session.events)[0], [])

    def test_an_oversized_or_sub_microsecond_budget(self) -> None:
        with self.assertRaises(ValueError):
            Session(make_case(), budget_seconds=2e10, clock=FakeClock())
        with self.assertRaises(ValueError):
            make_case(timeBudgetSeconds=20000000000)
        clock = FakeClock()
        session = Session(make_case(), budget_seconds=0.0000004, clock=clock)
        response = session.invoke("submit", {})
        self.assertIs(response["output"]["timeBudgetExhausted"], False)
        self.assertGreater(response["output"]["remainingSeconds"], 0)

    def test_an_unusual_clock_offset_is_written_in_utc(self) -> None:
        moment = datetime(2026, 1, 1, tzinfo=timezone(timedelta(seconds=30)))
        session = Session(make_case(), clock=lambda: moment)
        self.assertTrue(session.events[0]["ts"].endswith("Z"))
        self.assertEqual(validate(session.events)[0], [])

    def test_an_absurdly_long_dose_literal_is_rejected(self) -> None:
        session = Session(make_case(), clock=FakeClock())
        long_dose = "1." + "0" * 50 + "1"
        response = session.invoke(
            "prescribe",
            {
                "rows": [
                    {"medication": "med-alpha", "dose": 2, "days": 1},
                    {"medication": "med-alpha", "dose": long_dose, "days": 1},
                ]
            },
        )
        self.assertEqual(response["status"], "partial")
        self.assertEqual(response["output"]["rejected"][0]["reason"], "invalid dose")

    def test_a_replaced_trace_file_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            trace = Path(tmp) / "trace.jsonl"
            session = Session(make_case(), trace_path=trace, clock=FakeClock())
            moved = Path(tmp) / "moved.jsonl"
            trace.rename(moved)
            other = Session(make_case(), trace_path=trace, clock=FakeClock())
            self.assertEqual(session.invoke("list_chart", {})["errorCode"], "STORAGE_ERROR")
            self.assertEqual(len(load_jsonl(moved)), 1)
            self.assertEqual(other.invoke("list_chart", {})["status"], "success")

    def test_trace_path_is_reported_normalized(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session = Session(make_case(), trace_path=Path(tmp) / "missing" / ".." / "t.jsonl", clock=FakeClock())
            self.assertEqual(session.trace_path, str(Path(tmp) / "t.jsonl"))

    def test_a_failed_write_leaves_the_session_and_trace_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            trace = Path(tmp) / "trace.jsonl"
            session = Session(make_case(), trace_path=trace, clock=FakeClock())
            with mock.patch("clinic_eval.clinic.os.replace", side_effect=OSError("disk full")):
                failed = session.invoke("save_instructions", {"instructions": "新嘱托"})
                self.assertEqual((failed["status"], failed["errorCode"]), ("failed", "STORAGE_ERROR"))
                stored = session.invoke("submit", {})
                self.assertEqual(stored["errorCode"], "STORAGE_ERROR")
            self.assertEqual(len(session.events), 1)
            self.assertFalse(session.submitted)
            self.assertEqual(session.invoke("list_chart", {})["output"]["instructions"], "")
            self.assertEqual(session.invoke("submit", {})["status"], "success")
            self.assertEqual(validate(load_jsonl(trace))[0], [])

    def test_responses_and_events_are_copies(self) -> None:
        session = Session(make_case(), clock=FakeClock())
        response = session.invoke("save_diagnosis", {"items": [{"name": "dx-alpha", "certainty": "confirmed"}]})
        response["output"]["diagnosis"].clear()
        events = session.events
        events.clear()
        self.assertEqual(session.events[-1]["output"]["diagnosis"], [{"name": "dx-alpha", "certainty": "confirmed"}])

    def test_a_deeply_nested_payload_is_refused(self) -> None:
        session = Session(make_case(), clock=FakeClock())
        nested: object = 1
        for _ in range(60):
            nested = [nested]
        response = session.invoke("save_instructions", {"instructions": "x", "note": nested})
        self.assertEqual((response["status"], response["errorCode"]), ("failed", "INVALID_PAYLOAD"))
        self.assertEqual(validate(session.events)[0], [])

    def test_long_questions_are_refused(self) -> None:
        session = Session(make_case(), clock=FakeClock())
        self.assertEqual(session.invoke("ask_patient", {"question": "咳" * 1001})["errorCode"], "INVALID_INPUT")

    def test_a_run_id_with_private_content_is_refused(self) -> None:
        with self.assertRaisesRegex(ValueError, "private"):
            Session(make_case(), run_id=EMAIL_LIKE, clock=FakeClock())


if __name__ == "__main__":
    unittest.main()
