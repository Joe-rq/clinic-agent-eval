from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from clinic_eval.clinic import Session
from clinic_eval.common import load_jsonl
from clinic_eval.validate import validate
from helpers import make_case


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


if __name__ == "__main__":
    unittest.main()
