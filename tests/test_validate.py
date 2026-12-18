from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from clinic_eval.common import write_jsonl
from clinic_eval.privacy import PROBLEM_KINDS
from clinic_eval.redact import clean_event
from clinic_eval.validate import PRIVACY_MESSAGES, validate, validate_file
from helpers import (
    EMAIL_LIKE,
    FULL_PAGE_LIKE,
    LONE_SURROGATE,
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
        self.assertEqual((errors, warnings), ([], []))

    def test_empty_trace_warns(self) -> None:
        self.assertEqual(validate([]), ([], ["empty trace"]))

    def test_missing_required_fields(self) -> None:
        event = envelope("chart_read")
        del event["errorCode"]
        errors, _ = validate([event])
        self.assertTrue(any("missing fields ['errorCode']" in error for error in errors), errors)

    def test_duration_must_be_a_nonnegative_number(self) -> None:
        for bad in (-1, True, "10", None, float("inf"), float("nan")):
            with self.subTest(duration=bad):
                errors, _ = validate([envelope("chart_read", durationMs=bad)])
                self.assertTrue(any("durationMs" in error for error in errors), errors)

    def test_envelope_strings_must_be_non_empty_strings(self) -> None:
        cases = {
            "tool": ({"tool": ""}, "tool must be a non-empty string"),
            "tool-list": ({"tool": ["chart_read"]}, "tool must be a non-empty string"),
            "actionId": ({"actionId": ""}, "actionId must be a non-empty string"),
            "actionId-null": ({"actionId": None}, "actionId must be a non-empty string"),
            "runId": ({"runId": ""}, "runId must be null or a non-empty string"),
            "caseId": ({"caseId": ""}, "caseId must be null or a non-empty string"),
            "caseId-blank": ({"caseId": "  "}, "caseId must be null or a non-empty string"),
            "caseId-number": ({"caseId": 1}, "caseId must be null or a non-empty string"),
            "failureId": ({"failureId": ["E02"]}, "failureId must be a string"),
        }
        for name, (overrides, expected) in cases.items():
            with self.subTest(field=name):
                errors, _ = validate([envelope("chart_read") | overrides])
                self.assertTrue(any(expected in error for error in errors), (expected, errors))

    def test_malformed_enums_are_errors_not_crashes(self) -> None:
        for status in ([], {}, 1, None):
            with self.subTest(status=status):
                errors, _ = validate([envelope("chart_read", status=status)])
                self.assertTrue(any("invalid status" in error for error in errors), errors)

    def test_other_envelope_types_are_checked(self) -> None:
        cases = {
            "input-string": ({"input": "bad"}, "input must be an object"),
            "output-list": ({"output": []}, "output must be an object"),
            "errorCode-object": ({"errorCode": {}}, "errorCode must be null or a non-empty string"),
            "failureId-blank": ({"failureId": ""}, "failureId must be a non-empty string"),
            "type-empty": ({"type": ""}, "type must be a non-empty string"),
        }
        for name, (overrides, expected) in cases.items():
            with self.subTest(case=name):
                errors, _ = validate([envelope("chart_read") | overrides])
                self.assertTrue(any(expected in error for error in errors), (expected, errors))

    def test_tool_is_checked_even_when_a_type_names_the_event(self) -> None:
        event = envelope("chart_read") | {"tool": ["chart_read"], "type": "question_asked"}
        errors, _ = validate([event])
        self.assertTrue(any("tool must be a non-empty string" in error for error in errors), errors)

    def test_null_run_id_is_allowed(self) -> None:
        errors, _ = validate([envelope("chart_read", runId=None)])
        self.assertEqual(errors, [])

    def test_duplicate_action_id(self) -> None:
        errors, _ = validate([envelope("chart_read"), envelope("chart_read")])
        self.assertTrue(any("duplicate actionId a-1" in error for error in errors))

    def test_timestamps(self) -> None:
        errors, _ = validate([envelope("chart_read", ts="2026-01-01T00:00:00")])
        self.assertTrue(any("timestamp must include timezone" in error for error in errors), errors)
        errors, _ = validate([envelope("chart_read", ts="not a date")])
        self.assertTrue(any("invalid or missing ts" in error for error in errors), errors)
        for good in ("2026-01-01T00:00:00.5Z", "2026-01-01T00:00:00.123456Z", "2026-01-01T08:00:00+08:00"):
            with self.subTest(ts=good):
                self.assertEqual(validate([envelope("chart_read", ts=good)])[0], [])

    def test_timestamps_are_checked_whatever_the_run_id_looks_like(self) -> None:
        for run_id in ("run-test", None, 7):
            with self.subTest(run_id=run_id):
                errors, _ = validate([envelope("chart_read", runId=run_id, ts="2026-01-01T00:00:00")])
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

    def test_no_case_events_between_snapshot_and_submission(self) -> None:
        question, snapshot, submitted = valid_case()
        write = envelope(
            "instructions_saved", action="w-1", input={"instructions": "多饮水"}, output={"instructions": "多饮水"}
        )
        errors, _ = validate([question, snapshot, write, submitted])
        self.assertTrue(
            any("case events after chart_snapshot (instructions_saved)" in error for error in errors), errors
        )

    def test_unknown_tools_cannot_write_between_snapshot_and_submission(self) -> None:
        question, snapshot, submitted = valid_case()
        errors, _ = validate([question, snapshot, envelope("custom_write", action="z-1"), submitted])
        self.assertTrue(any("case events after chart_snapshot (custom_write)" in error for error in errors), errors)

    def test_a_partial_append_is_checked_and_a_skipped_one_cannot_accept_rows(self) -> None:
        partial = envelope(
            "tests_ordered", action="o-1", status="partial", input={"names": ["x"]}, output={"accepted": [{"index": 5}]}
        )
        errors, _ = validate([partial])
        self.assertTrue(any("out of range" in error for error in errors), errors)
        skipped = envelope(
            "tests_ordered", action="o-2", status="skipped", input={"names": ["x"]}, output={"accepted": [{"index": 0}]}
        )
        errors, _ = validate([skipped])
        self.assertTrue(any("accepted rows on a skipped event" in error for error in errors), errors)

    def test_submission_budget_fields_are_checked(self) -> None:
        question, snapshot, submitted = valid_case()
        bad = {**submitted, "output": {"timeBudgetExhausted": "true", "remainingSeconds": -1}}
        errors, _ = validate([question, snapshot, bad])
        self.assertTrue(any("timeBudgetExhausted must be a boolean" in error for error in errors), errors)
        self.assertTrue(any("remainingSeconds must be a nonnegative number" in error for error in errors), errors)

    def test_a_replacement_write_needs_a_proper_input(self) -> None:
        bad = envelope("instructions_saved", action="i-1", input={"instructions": None}, output={"instructions": ""})
        errors, _ = validate(
            [envelope("question_asked", action="q-1", input={"question": "?"}), bad, *valid_case(snapshot=chart())[1:]]
        )
        self.assertTrue(any("input.instructions must be a string" in error for error in errors), errors)
        missing = envelope("instructions_saved", action="i-1", input={}, output={})
        errors, _ = validate([missing])
        self.assertTrue(any("needs input.instructions" in error for error in errors), errors)
        wrong = envelope("diagnosis_saved", action="d-1", input={"items": "x"}, output={"diagnosis": []})
        errors, _ = validate([wrong])
        self.assertTrue(any("input.items must be a list" in error for error in errors), errors)

    def test_a_skipped_event_cannot_carry_malformed_accepted(self) -> None:
        for accepted in ({"index": 0}, "x", False):
            with self.subTest(accepted=accepted):
                event = envelope(
                    "tests_ordered",
                    action="o-1",
                    status="skipped",
                    input={"names": ["x"]},
                    output={"accepted": accepted},
                )
                errors, _ = validate([event])
                self.assertTrue(any("accepted must be a list" in error for error in errors), errors)

    def test_an_unknown_tool_after_submission_is_an_error(self) -> None:
        errors, _ = validate([*valid_case(), envelope("custom_write", action="a-4")])
        self.assertTrue(any("case events after case_submitted (custom_write)" in error for error in errors), errors)

    def test_accepted_rows_of_appending_tools_are_checked(self) -> None:
        def order(output: dict) -> dict:
            return envelope("tests_ordered", action="o-1", input={"names": ["test-alpha"]}, output=output)

        cases = [
            ({"accepted": "x"}, "accepted must be a list"),
            ({"accepted": [{"index": "0"}]}, "accepted[0].index must be an integer"),
            ({"accepted": [{"index": 3}]}, "accepted[0].index 3 is out of range"),
            ({"accepted": [{"index": 0}, {"index": 0}]}, "accepted[1].index 0 is repeated"),
        ]
        for output, expected in cases:
            with self.subTest(case=expected):
                errors, _ = validate([order(output)])
                self.assertTrue(any(expected in error for error in errors), (expected, errors))
        self.assertEqual(validate([order({"accepted": [{"index": 0}], "rejected": []})])[0], [])

    def test_snapshot_must_succeed(self) -> None:
        errors, _ = validate([envelope("chart_snapshot", status="failed", output=chart())])
        self.assertTrue(any("chart_snapshot must have status success" in error for error in errors), errors)

    def test_a_rejected_submission_is_not_a_submission(self) -> None:
        question, snapshot, _ = valid_case()
        rejected = envelope("case_submitted", action="a-3", status="failed", errorCode="REQUIRED_INFORMATION_MISSING")
        more = envelope("question_asked", action="a-4", input={"question": "有过敏史吗？"})
        second = envelope("chart_snapshot", action="a-5", output=chart())
        accepted = envelope("case_submitted", action="a-6")
        self.assertEqual(validate([question, rejected, more, second, accepted])[0], [])
        errors, _ = validate([question, rejected])
        self.assertEqual(errors, [])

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
        row = {"medication": "med-alpha", "route": "口服", "dose": 2, "frequency": "每日2次", "days": 3}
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
            envelope(
                "prescriptions_issued", action="w-4", input={"rows": [row]}, output={"accepted": [], "rejected": []}
            ),
            envelope(
                "treatments_issued",
                action="w-5",
                input={"items": [{"name": "proc-alpha"}]},
                output={"accepted": [], "rejected": []},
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
        self.assertNotIn("invalid status", joined)

    def test_snapshot_value_domains(self) -> None:
        snapshot = chart(
            tests=[{"name": "test-alpha", "status": "whatever", "result": None}],
            diagnosis=[{"name": "dx-alpha", "certainty": "maybe"}],
        )
        errors, _ = validate([envelope("chart_snapshot", output=snapshot)])
        joined = "\n".join(errors)
        self.assertIn("tests[0] has invalid status 'whatever'", joined)
        self.assertIn("diagnosis[0] has invalid certainty 'maybe'", joined)

    def test_snapshot_numeric_rules_match_the_clinic(self) -> None:
        snapshot = chart(
            prescriptions=[
                {
                    "medication": "med-alpha",
                    "route": "口服",
                    "dose": "n/a",
                    "doseUnit": "片",
                    "frequency": "每日2次",
                    "days": 3,
                    "quantity": 1,
                    "quantityUnit": "盒",
                }
            ],
            treatments=[{"name": "proc-alpha", "frequency": "单次", "total": -1}],
        )
        errors, _ = validate([envelope("chart_snapshot", output=snapshot)])
        joined = "\n".join(errors)
        self.assertIn("prescriptions[0].dose must be a number or numeric string", joined)
        self.assertIn("treatments[0].total must be a nonnegative number", joined)
        valid = chart(
            prescriptions=[
                {
                    "medication": "med-alpha",
                    "route": "口服",
                    "dose": "2.5",
                    "doseUnit": "片",
                    "frequency": "每日2次",
                    "days": 3,
                    "quantity": 1,
                    "quantityUnit": "盒",
                }
            ],
            treatments=[{"name": "proc-alpha", "frequency": "单次", "total": 0}],
        )
        errors, _ = validate([envelope("chart_snapshot", output=valid)])
        self.assertEqual(errors, [])

    def test_snapshot_item_types(self) -> None:
        snapshot = chart(
            prescriptions=[
                {
                    "medication": "med-alpha",
                    "route": "口服",
                    "dose": {},
                    "doseUnit": "片",
                    "frequency": "每日2次",
                    "days": [],
                    "quantity": None,
                    "quantityUnit": "盒",
                }
            ],
            diagnosis=[{"name": [], "certainty": "confirmed"}],
            treatments=[{"name": "proc-alpha", "frequency": "单次", "total": True}],
        )
        errors, _ = validate([envelope("chart_snapshot", output=snapshot)])
        joined = "\n".join(errors)
        self.assertIn("prescriptions[0].dose must be a number or numeric string", joined)
        self.assertIn("prescriptions[0].days must be an integer", joined)
        self.assertIn("prescriptions[0].quantity must be a nonnegative number", joined)
        self.assertIn("diagnosis[0].name must be a string", joined)
        self.assertIn("treatments[0].total must be a nonnegative number", joined)


class ValidatePrivacyTests(unittest.TestCase):
    SAMPLES = {
        "email": {"note": EMAIL_LIKE},
        "phone": {"note": PHONE_LIKE},
        "token": {"note": TOKEN_LIKE},
        "personal_path": {"screenshot": PERSONAL_PATH_LIKE},
        "identity": {"patientName": "某人"},
        "raw_text": {"text": "raw page"},
        "full_page": {"page": FULL_PAGE_LIKE},
        "invalid_unicode": {"note": "bad " + LONE_SURROGATE},
    }

    def assert_detected(self, event: dict, fragment: str) -> None:
        errors, _ = validate([event])
        self.assertTrue(any(fragment in error for error in errors), (fragment, errors))

    def test_every_kind_has_a_sample_and_a_message(self) -> None:
        self.assertEqual(set(PRIVACY_MESSAGES), set(PROBLEM_KINDS))
        for kind, output in self.SAMPLES.items():
            with self.subTest(kind=kind):
                errors, _ = validate([envelope("chart_read", output=output)])
                self.assertTrue(any(PRIVACY_MESSAGES[kind][0] in error for error in errors), (kind, errors))

    def test_contact_details_and_credentials(self) -> None:
        self.assert_detected(envelope("chart_read", output={"note": EMAIL_LIKE}), "email detected at output.note")
        self.assert_detected(envelope("chart_read", output={"note": PHONE_LIKE}), "phone detected at output.note")
        self.assert_detected(
            envelope("chart_read", output={"note": "Bearer " + "x" * 24}), "token/cookie detected at output.note"
        )
        self.assert_detected(
            envelope("chart_read", output={"note": "Cookie: " + "session=" + "x" * 5}),
            "token/cookie detected at output.note",
        )
        self.assert_detected(
            envelope("chart_read", output={"note": TOKEN_LIKE}), "token/cookie detected at output.note"
        )
        self.assert_detected(
            envelope("chart_read", output={"rows": [{"note": PRIVATE_KEY_LIKE}]}),
            "token/cookie detected at output.rows[0].note",
        )

    def test_an_ordinary_sentence_with_the_word_cookie_is_not_a_credential(self) -> None:
        errors, _ = validate([envelope("chart_read", output={"note": "I ate a Cookie: two of them"})])
        self.assertEqual(errors, [])

    def test_identity_fields(self) -> None:
        self.assert_detected(
            envelope("chart_read", output={"patientName": "某人"}),
            "direct identity field detected at output.patientName",
        )
        self.assert_detected(
            envelope("chart_read", output={"patientName": None}), "direct identity field detected at output.patientName"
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
        self.assert_detected(
            envelope("chart_read", output={"note": "see /root/.ssh/id and /var/log/x"}),
            "absolute personal path detected at output.note",
        )

    def test_urls_and_relative_paths_are_not_personal_paths(self) -> None:
        for text in (
            "https://var/log/x",
            "http://etc/hosts",
            "https://tmp/a.png",
            "runs/var/data.json",
            "runs/demo/screenshots/a.png",
        ):
            with self.subTest(text=text):
                errors, _ = validate([envelope("chart_read", output={"note": text})])
                self.assertEqual(errors, [])

    def test_object_keys_are_checked_too(self) -> None:
        event = envelope("chart_read", output={EMAIL_LIKE: "v", PERSONAL_PATH_LIKE: 1})
        errors, _ = validate([event])
        self.assertTrue(any("email detected at output.[EMAIL]" in error for error in errors), errors)
        self.assertFalse(any(EMAIL_LIKE in error for error in errors), errors)
        self.assertFalse(any(PERSONAL_PATH_LIKE in error for error in errors), errors)
        self.assertTrue(any("absolute personal path detected" in error for error in errors), errors)

    def test_error_messages_do_not_echo_the_sensitive_value(self) -> None:
        errors, _ = validate([envelope("chart_read", output={EMAIL_LIKE: "v"})])
        self.assertTrue(errors)
        self.assertFalse(any(EMAIL_LIKE in error for error in errors), errors)
        errors, _ = validate([envelope("chart_read", status=EMAIL_LIKE)])
        self.assertFalse(any(EMAIL_LIKE in error for error in errors), errors)
        untrusted, warnings = validate([envelope(EMAIL_LIKE)])
        self.assertFalse(any(EMAIL_LIKE in text for text in untrusted + warnings))
        repeated = [envelope("chart_read", action=TOKEN_LIKE), envelope("chart_read", action=TOKEN_LIKE)]
        errors, warnings = validate(repeated)
        joined = " ".join(errors + warnings)
        self.assertIn("duplicate actionId [TOKEN]", joined)
        self.assertNotIn(TOKEN_LIKE, joined)

    def test_a_phone_number_stored_as_a_json_number_is_detected(self) -> None:
        errors, _ = validate([envelope("chart_read", output={"phone": int(PHONE_LIKE)})])
        self.assertTrue(any("phone detected" in error for error in errors), errors)

    def test_a_sensitive_key_does_not_leak_through_paths_below_it(self) -> None:
        event = envelope("chart_read", output={EMAIL_LIKE: {"text": "dump", "v": PHONE_LIKE}})
        errors, _ = validate([event])
        joined = "\n".join(errors)
        self.assertNotIn(EMAIL_LIKE, joined)
        self.assertNotIn(PHONE_LIKE, joined)
        self.assertIn("raw page dump under a text key at output.[EMAIL].text", joined)
        self.assertIn("phone detected at output.[EMAIL].v", joined)

    def test_new_credential_and_phone_forms(self) -> None:
        header = "Set-Cookie: " + "session=" + "abc; HttpOnly"
        for text in (header, "138" + " 0013 8000", "138" + "-0013-8000"):
            with self.subTest(text=text):
                event = envelope("chart_read", output={"x": text})
                self.assertTrue(validate([event])[0])
                self.assertEqual(validate([clean_event(event)])[0], [])

    def test_more_path_forms_are_recognised_and_text_is_not_a_path(self) -> None:
        rooted = "\\" + "Users" + "\\" + "alice" + "\\" + "x"
        for path in ("/private/" + "var/folders/x/T/a.png", rooted, "file://localhost/Users/" + "me/x"):
            with self.subTest(path=path):
                self.assertTrue(validate([envelope("chart_read", output={"x": path})])[0], path)
        for text in ("\\d+", "\\section"):
            errors, _ = validate([envelope("chart_read", output={"x": text})])
            self.assertFalse(any("path" in error for error in errors), errors)

    def test_privacy_paths_are_shortened_and_made_printable(self) -> None:
        long_key = EMAIL_LIKE + " " + "a" * 1000
        errors, _ = validate([envelope("chart_read", output={long_key: 1})])
        self.assertTrue(errors)
        self.assertTrue(all(len(error) < 220 for error in errors), [len(error) for error in errors])
        errors, _ = validate([envelope("chart_read", output={LONE_SURROGATE + "a" * 1000: 1})])
        joined = "".join(errors)
        self.assertTrue(any("unpaired surrogate" in error for error in errors), errors)
        self.assertNotIn(LONE_SURROGATE, joined)
        self.assertTrue(all(len(error) < 220 for error in errors), [len(error) for error in errors])

    def test_path_forms_are_recognised(self) -> None:
        for path in ("c:" + "\\users\\someone\\secret.txt", "/Users/" + "李明/abc"):
            with self.subTest(path=path):
                self.assertTrue(validate([envelope("chart_read", output={"x": path})])[0])

    def test_other_error_messages_are_masked_and_bounded(self) -> None:
        errors, _ = validate([*valid_case(), envelope(TOKEN_LIKE, action="z-1")])
        joined = " ".join(errors)
        self.assertNotIn(TOKEN_LIKE, joined)
        self.assertIn("[TOKEN]", joined)
        order = envelope("tests_ordered", input={"names": ["x"]}, output={"accepted": [{"index": int(PHONE_LIKE)}]})
        errors, _ = validate([order])
        self.assertFalse(any(PHONE_LIKE in error for error in errors), errors)
        self.assertTrue(any("[PHONE]" in error for error in errors), errors)
        errors, _ = validate([envelope("chart_read", status={"patientName": "fake-patient"})])
        self.assertFalse(any("fake-patient" in error for error in errors))
        snapshot = chart(tests=[{"name": "t", "status": "x" * 5000, "result": None}])
        errors, _ = validate([envelope("chart_snapshot", output=snapshot)])
        self.assertTrue(all(len(error) < 160 for error in errors), [len(error) for error in errors])

    def test_validate_messages_never_echo_containers_or_tokens(self) -> None:
        order = envelope(
            "tests_ordered",
            action="o-1",
            status=TOKEN_LIKE,
            input={"names": ["x"]},
            output={"accepted": [{"index": 0}]},
        )
        errors, warnings = validate([order])
        joined = " ".join(errors + warnings)
        self.assertNotIn(TOKEN_LIKE, joined)
        snapshot = chart(tests=[{"name": "t", "status": {"patientName": "DEMO"}, "result": None}])
        errors, _ = validate([envelope("chart_snapshot", output=snapshot)])
        self.assertFalse(any("DEMO" in error for error in errors), errors)
        errors, warnings = validate([envelope("chart_read") | {"tool": {"realName": "DEMO"}}])
        self.assertFalse(any("DEMO" in text for text in errors + warnings))

    def test_unpaired_surrogate(self) -> None:
        self.assert_detected(
            envelope("chart_read", output={"note": "bad " + LONE_SURROGATE}),
            "unpaired surrogate character at output.note",
        )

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

    def test_event_source_field(self) -> None:
        for source in ("server", "agent"):
            errors, warnings = validate([envelope("chart_read", source=source)])
            self.assertEqual((errors, warnings), ([], []))
        errors, warnings = validate([envelope("chart_read", source="mirror")])
        self.assertEqual(errors, [])
        self.assertTrue(any("unknown event source 'mirror'" in warning for warning in warnings))
        errors, _ = validate([envelope("chart_read", source="")])
        self.assertTrue(any("source must be a non-empty string" in error for error in errors))
        errors, _ = validate([envelope("chart_read", source=None)])
        self.assertTrue(any("source must be a non-empty string" in error for error in errors))


class ValidateCliTests(unittest.TestCase):
    def test_exit_code_follows_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            good, bad = Path(tmp) / "good.jsonl", Path(tmp) / "bad.jsonl"
            write_jsonl(good, valid_trace())
            write_jsonl(bad, [envelope("chart_read", status="done")])
            self.assertEqual(validate_file(good)["errors"], [])
            self.assertEqual(run_cli("validate", str(good))[0], 0)
            self.assertEqual(run_cli("validate", str(bad))[0], 1)


class R3PrivacyShapesTests(unittest.TestCase):
    def test_structured_cookie_shapes_are_detected(self) -> None:
        token = "synthetic" + "TokenXY"
        outputs = [
            {"Cookie": {"sid": token}},
            {"Cookie": {"sid": {"nested": token}}},
            {"Set-Cookie": [["sid=" + token]]},
            {"headers": {"Cookie": {"sid": token}}},
            {"headers": [["Cookie", token]]},
            {"headers": [["Cookie", "sid=" + token]]},
            {"headers": [{"name": "Cookie", "value": token}]},
            {"headers": [{"key": "set-cookie", "value": [token]}]},
        ]
        for output in outputs:
            with self.subTest(output=list(output)):
                errors, _ = validate([envelope("chart_read", output=output)])
                self.assertTrue(any("token/cookie detected" in error for error in errors), errors)

    def test_placeholder_only_cookie_fields_are_clean(self) -> None:
        for output in (
            {"headers": {"Cookie": "[TOKEN]"}},
            {"Cookie": {"sid": "[TOKEN]_2"}},
            {"headers": [["Cookie", "[TOKEN]"]]},
            {"headers": [{"name": "Cookie", "value": {"sid": "[TOKEN]"}}]},
        ):
            with self.subTest(output=output):
                self.assertEqual(validate([envelope("chart_read", output=output)])[0], [])

    def test_bearer_next_to_non_ascii_text_is_detected(self) -> None:
        token = "synthetic" + "TokenXY"
        for prefix in ("认证", "认证：", "第一行\n", "（"):
            text = prefix + "Bearer " + token
            with self.subTest(prefix=prefix):
                errors, _ = validate([envelope("chart_read", output={"note": text})])
                self.assertTrue(any("token/cookie detected at output.note" in error for error in errors), errors)


class R4PrivacyShapeTests(unittest.TestCase):
    def test_base64_padding_cookie_value_is_not_treated_as_masked(self) -> None:
        token = "demo" + "VALUE="
        errors, _ = validate([envelope("chart_read", output={"Cookie": {"sid": token}})])
        self.assertTrue(any("token/cookie detected" in error for error in errors), errors)
        errors, _ = validate([envelope("chart_read", output={"headers": [["Cookie", token]]})])
        self.assertTrue(any("token/cookie detected" in error for error in errors), errors)

    def test_bare_header_pairs_and_boolean_values_are_detected(self) -> None:
        token = "synthetic" + "TokenXY"
        outputs = [
            {"headers": ["Cookie", token]},
            {"headers": {"name": "Cookie", "value": token}},
            {"headers": [{"name": "Cookie", "value": True}]},
            {"headers": [{"key": "Set-Cookie", "value": False}]},
            {"headers": ["Set-Cookie", 42]},
        ]
        for output in outputs:
            with self.subTest(output=output):
                errors, _ = validate([envelope("chart_read", output=output)])
                self.assertTrue(any("token/cookie detected" in error for error in errors), errors)


if __name__ == "__main__":
    unittest.main()
