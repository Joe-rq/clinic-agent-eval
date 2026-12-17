from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from clinic_eval.common import write_jsonl
from clinic_eval.validate import validate, validate_file
from helpers import (
    EMAIL_LIKE,
    FULL_PAGE_LIKE,
    PERSONAL_PATH_LIKE,
    PHONE_LIKE,
    PRIVATE_KEY_LIKE,
    TOKEN_LIKE,
    UNC_PATH_LIKE,
    WINDOWS_PATH_LIKE,
    chart,
    envelope,
    run_cli,
    ts,
    valid_case,
    valid_trace,
)


class ValidateEnvelopeTests(unittest.TestCase):
    def test_valid_trace_passes_without_warnings(self) -> None:
        errors, warnings = validate(valid_trace())
        self.assertEqual(errors, [])
        self.assertEqual(warnings, [])

    def test_missing_required_fields(self) -> None:
        event = envelope("chart_read")
        del event["errorCode"]
        errors, _ = validate([event])
        self.assertTrue(any("missing fields ['errorCode']" in error for error in errors), errors)

    def test_duration_must_be_a_nonnegative_number(self) -> None:
        for bad in (-1, True, "10", None):
            with self.subTest(duration=bad):
                errors, _ = validate([envelope("chart_read", durationMs=bad)])
                self.assertTrue(any("durationMs" in error for error in errors), errors)

    def test_invalid_status(self) -> None:
        errors, _ = validate([envelope("chart_read", status="done")])
        self.assertTrue(any("invalid status 'done'" in error for error in errors))

    def test_duplicate_action_id(self) -> None:
        errors, _ = validate([envelope("chart_read"), envelope("chart_read")])
        self.assertTrue(any("duplicate actionId a-1" in error for error in errors))

    def test_timestamp_needs_timezone(self) -> None:
        errors, _ = validate([envelope("chart_read", ts="2026-01-01T00:00:00")])
        self.assertTrue(any("timestamp must include timezone" in error for error in errors))

    def test_timestamps_are_checked_whatever_the_run_id_looks_like(self) -> None:
        for run_id in ("run-test", None, 7):
            with self.subTest(run_id=run_id):
                errors, _ = validate([envelope("chart_read", run_id=run_id, ts="2026-01-01T00:00:00")])
                self.assertTrue(any("timestamp must include timezone" in error for error in errors), errors)

    def test_timestamps_must_not_go_backwards(self) -> None:
        events = [envelope("chart_read", action="a-1", ts=ts(5)), envelope("chart_read", action="a-2", ts=ts(1))]
        errors, _ = validate(events)
        self.assertTrue(any("earlier than the previous event" in error for error in errors))

    def test_mixed_run_ids(self) -> None:
        events = [envelope("chart_read", action="a-1"), envelope("chart_read", action="a-2", runId="run-other")]
        errors, _ = validate(events)
        self.assertIn("mixed runId values in one trace", errors)


class ValidateCaseStructureTests(unittest.TestCase):
    def test_submitted_without_snapshot(self) -> None:
        events = valid_case()[0:1] + valid_case()[2:]
        errors, _ = validate(events)
        self.assertTrue(
            any("case case-1: submitted without a chart_snapshot event" in error for error in errors), errors
        )

    def test_snapshot_after_submit(self) -> None:
        question, snapshot, submitted = valid_case()
        errors, _ = validate([question, submitted, snapshot])
        self.assertTrue(any("chart_snapshot is written after case_submitted" in error for error in errors), errors)

    def test_case_events_after_submit(self) -> None:
        events = [*valid_case(), envelope("question_asked", action="a-4", input={"question": "还有吗？"})]
        errors, _ = validate(events)
        self.assertTrue(any("case events after case_submitted (question_asked)" in error for error in errors), errors)

    def test_anywhere_tools_may_follow_a_submission(self) -> None:
        events = [*valid_case(), envelope("handoff", action="a-4", case_id=None), envelope("error", action="a-5")]
        errors, _ = validate(events)
        self.assertEqual(errors, [])

    def test_second_snapshot(self) -> None:
        events = [*valid_case(), envelope("chart_snapshot", action="a-4", output=chart())]
        errors, _ = validate(events)
        self.assertTrue(any("2 chart_snapshot events" in error for error in errors), errors)
        self.assertTrue(any("case events after case_submitted (chart_snapshot)" in error for error in errors))

    def test_unsubmitted_case_with_snapshot_is_allowed(self) -> None:
        errors, _ = validate(valid_case()[:2])
        self.assertEqual(errors, [])

    def test_case_tool_requires_case_id_and_run_tool_requires_null(self) -> None:
        errors, _ = validate([envelope("question_asked", case_id=None)])
        self.assertTrue(any("case tool 'question_asked' requires caseId" in error for error in errors))
        errors, _ = validate([envelope("run_started", case_id="case-1")])
        self.assertTrue(any("run-level tool 'run_started' must have caseId null" in error for error in errors))

    def test_declared_fields_of_every_write_tool_validate(self) -> None:
        question, _, submitted = valid_case()
        writes = [
            envelope(
                "tests_ordered", action="w-1", input={"names": ["test-alpha"]}, output={"accepted": [], "rejected": []}
            ),
            envelope(
                "instructions_saved", action="w-2", input={"instructions": "多饮水"}, output={"instructions": "多饮水"}
            ),
            envelope(
                "diagnosis_saved", action="w-3", input={"items": [{"name": "dx-alpha"}]}, output={"diagnosis": []}
            ),
        ]
        errors, _ = validate([question, *writes, envelope("chart_snapshot", action="s-1", output=chart()), submitted])
        self.assertEqual(errors, [])

    def test_invalid_snapshot_content(self) -> None:
        snapshot = chart()
        del snapshot["allergy"]
        snapshot["tests"] = [{"name": "test-alpha"}]
        errors, _ = validate([envelope("chart_snapshot", output=snapshot)])
        joined = "\n".join(errors)
        self.assertIn("invalid chart_snapshot: missing fields ['allergy']", joined)
        self.assertIn("tests[0] is missing keys ['result', 'status']", joined)

    def test_snapshot_value_domains(self) -> None:
        snapshot = chart(
            tests=[{"name": "test-alpha", "status": "whatever", "result": None}],
            diagnosis=[{"name": "dx-alpha", "certainty": "maybe"}],
        )
        errors, _ = validate([envelope("chart_snapshot", output=snapshot)])
        joined = "\n".join(errors)
        self.assertIn("tests[0] has invalid status 'whatever'", joined)
        self.assertIn("diagnosis[0] has invalid certainty 'maybe'", joined)


class ValidatePrivacyTests(unittest.TestCase):
    def assert_detected(self, event: dict, fragment: str) -> None:
        errors, _ = validate([event])
        self.assertTrue(any(fragment in error for error in errors), (fragment, errors))

    def test_contact_details_and_credentials(self) -> None:
        self.assert_detected(envelope("chart_read", output={"note": EMAIL_LIKE}), "email detected at output.note")
        self.assert_detected(envelope("chart_read", output={"note": PHONE_LIKE}), "phone detected at output.note")
        self.assert_detected(
            envelope("chart_read", output={"note": "Bearer " + "x" * 24}), "token/cookie detected at output.note"
        )
        self.assert_detected(
            envelope("chart_read", output={"note": TOKEN_LIKE}), "token/cookie detected at output.note"
        )
        self.assert_detected(
            envelope("chart_read", output={"rows": [{"note": PRIVATE_KEY_LIKE}]}),
            "token/cookie detected at output.rows[0].note",
        )

    def test_identity_fields(self) -> None:
        self.assert_detected(
            envelope("chart_read", output={"patientName": "某人"}),
            "direct identity field detected at output.patientName",
        )
        self.assert_detected(
            envelope("chart_read", output={"nested": {"realName": "某人"}}),
            "direct identity field detected at output.nested.realName",
        )

    def test_personal_paths(self) -> None:
        self.assert_detected(
            envelope("chart_read", output={"screenshot": PERSONAL_PATH_LIKE}),
            "absolute personal path detected at output.screenshot",
        )
        self.assert_detected(
            envelope("chart_read", output={"screenshot": WINDOWS_PATH_LIKE}),
            "absolute personal path detected at output.screenshot",
        )
        self.assert_detected(
            envelope("chart_read", output={"screenshot": UNC_PATH_LIKE}),
            "absolute personal path detected at output.screenshot",
        )

    def test_run_relative_paths_are_fine(self) -> None:
        errors, _ = validate([envelope("chart_read", output={"screenshot": "runs/demo/screenshots/a.png"})])
        self.assertEqual(errors, [])

    def test_raw_page_dumps(self) -> None:
        self.assert_detected(
            envelope("chart_read", output={"page": FULL_PAGE_LIKE}), "full-page text detected at output.page"
        )
        self.assert_detected(
            envelope("chart_read", output={"text": "raw page"}), "raw page dump under a text key at output.text"
        )
        self.assert_detected(envelope("chart_read", text="raw page"), "raw page dump under a text key at text")
        self.assert_detected(
            envelope("chart_read", output={"rows": [{"text": "raw page"}]}),
            "raw page dump under a text key at output.rows[0].text",
        )

    def test_question_and_instruction_text_is_allowed(self) -> None:
        events = [
            envelope("question_asked", action="a-1", input={"question": "哪里不舒服？"}, output={"reply": "咳嗽"}),
            envelope(
                "instructions_saved",
                action="a-2",
                input={"instructions": "多饮水，按时复诊"},
                output={"instructions": "x"},
            ),
        ]
        errors, _ = validate(events)
        self.assertEqual(errors, [])

    def test_every_problem_in_an_event_is_reported(self) -> None:
        event = envelope("chart_read", output={"note": EMAIL_LIKE, "screenshot": PERSONAL_PATH_LIKE, "text": "raw"})
        errors, _ = validate([event])
        self.assertEqual(len(errors), 3, errors)


class ValidateWarningsTests(unittest.TestCase):
    def test_unknown_tool_warns(self) -> None:
        _, warnings = validate([envelope("custom_tool")])
        self.assertTrue(any("unknown tool 'custom_tool'" in warning for warning in warnings))

    def test_unknown_failure_id_warns(self) -> None:
        _, warnings = validate([envelope("chart_read", failureId="E99")])
        self.assertTrue(any("unknown failureId 'E99'" in warning for warning in warnings))
        _, warnings = validate([envelope("chart_read", failureId="E02")])
        self.assertEqual(warnings, [])

    def test_failed_event_without_error_code_warns(self) -> None:
        _, warnings = validate([envelope("chart_read", status="failed")])
        self.assertTrue(any("failed event missing errorCode" in warning for warning in warnings))


class ValidateCliTests(unittest.TestCase):
    def test_exit_code_follows_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            good, bad = Path(tmp) / "good.jsonl", Path(tmp) / "bad.jsonl"
            write_jsonl(good, valid_trace())
            write_jsonl(bad, [envelope("chart_read", status="done")])
            self.assertEqual(validate_file(good)["errors"], [])
            self.assertEqual(run_cli("validate", str(good))[0], 0)
            self.assertEqual(run_cli("validate", str(bad))[0], 1)


if __name__ == "__main__":
    unittest.main()
