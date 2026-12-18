from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from clinic_eval.common import load_jsonl, write_jsonl
from clinic_eval.redact import clean_event, clean_events, redact_text
from clinic_eval.validate import validate
from helpers import (
    EMAIL_LIKE,
    LONE_SURROGATE,
    PERSONAL_PATH_LIKE,
    PHONE_LIKE,
    PRIVATE_KEY_LIKE,
    TOKEN_LIKE,
    envelope,
    run_cli,
)

REPLACEMENT = "\ufffd"


class RedactTests(unittest.TestCase):
    def test_raw_page_text_is_removed_at_every_depth_but_declared_fields_are_kept(self) -> None:
        event = envelope(
            "instructions_saved",
            text="raw page",
            input={"instructions": "多饮水", "text": "raw page"},
            output={
                "instructions": "多饮水",
                "text": "output full page",
                "rows": [{"text": "nested full page", "value": 1}],
            },
        )
        cleaned = clean_event(event)
        self.assertNotIn("text", cleaned)
        self.assertEqual(cleaned["input"], {"instructions": "多饮水"})
        self.assertEqual(cleaned["output"], {"instructions": "多饮水", "rows": [{"value": 1}]})

    def test_common_contact_details_and_credentials_are_masked(self) -> None:
        text = f"mail {EMAIL_LIKE} phone {PHONE_LIKE} token {TOKEN_LIKE} path {PERSONAL_PATH_LIKE}"
        cleaned = redact_text(text)
        for secret in (EMAIL_LIKE, PHONE_LIKE, TOKEN_LIKE, PERSONAL_PATH_LIKE):
            self.assertNotIn(secret, cleaned)
        for placeholder in ("[EMAIL]", "[PHONE]", "[TOKEN]", "[PATH]"):
            self.assertIn(placeholder, cleaned)

    def test_private_key_block_is_removed_whole(self) -> None:
        self.assertEqual(redact_text("key:\n" + PRIVATE_KEY_LIKE + "\nend"), "key:\n[TOKEN]\nend")
        self.assertEqual(redact_text(PRIVATE_KEY_LIKE.split("\n")[0] + "\n" + "ZmFrZQ=="), "[TOKEN]")

    def test_object_keys_are_masked_too(self) -> None:
        cleaned = clean_event(envelope("chart_read", output={EMAIL_LIKE: "v", PERSONAL_PATH_LIKE: 1}))
        self.assertEqual(cleaned["output"], {"[EMAIL]": "v", "[PATH]": 1})

    def test_keys_that_redact_alike_stay_apart(self) -> None:
        event = envelope(
            "chart_read", output={EMAIL_LIKE: "first", "other@" + "corp.example": "second", "[EMAIL]": "third"}
        )
        # the literal [EMAIL] key is taken, so the masked keys step around it
        self.assertEqual(
            clean_event(event)["output"], {"[EMAIL]_2": "first", "[EMAIL]_3": "second", "[EMAIL]": "third"}
        )

    def test_identity_keys_are_removed_recursively(self) -> None:
        event = envelope(
            "chart_read", patientName="某人", output={"demographic": "x", "nested": [{"realName": "y", "value": 1}]}
        )
        cleaned = clean_event(event)
        self.assertNotIn("patientName", cleaned)
        self.assertEqual(cleaned["output"], {"nested": [{"value": 1}]})

    def test_an_empty_identity_field_is_still_an_identity_field(self) -> None:
        event = envelope("chart_read", output={"patientName": None, "nested": {"realName": ""}})
        self.assertTrue(validate([event])[0])
        self.assertEqual(clean_event(event)["output"], {"nested": {}})

    def test_unpaired_surrogates_are_replaced(self) -> None:
        cleaned = clean_event(envelope("chart_read", output={"note": "bad " + LONE_SURROGATE, LONE_SURROGATE: "key"}))
        self.assertEqual(cleaned["output"], {"note": "bad " + REPLACEMENT, REPLACEMENT: "key"})

    def test_overlapping_rules_mask_the_whole_credential(self) -> None:
        self.assertEqual(redact_text("Bearer " + PHONE_LIKE + ".opaqueXYZ"), "[TOKEN]")
        self.assertEqual(redact_text("Cookie: " + "session=" + "abc; key=" + PRIVATE_KEY_LIKE), "[TOKEN]")
        self.assertEqual(redact_text("sk-" + "proj-" + "a" * 24), "[TOKEN]")

    def test_a_number_that_is_a_phone_is_masked(self) -> None:
        event = envelope("chart_read", output={"phone": int(PHONE_LIKE)})
        self.assertTrue(validate([event])[0])
        cleaned = clean_event(event)
        self.assertEqual(cleaned["output"]["phone"], "[PHONE]")
        self.assertEqual(validate([cleaned])[0], [])

    def test_different_values_get_different_placeholders_across_a_trace(self) -> None:
        first = envelope("chart_read", case_id=EMAIL_LIKE, action="a-1")
        second = envelope("chart_read", case_id="other@" + "corp.example", action="a-2")
        cleaned = clean_events([first, second])
        self.assertEqual([event["caseId"] for event in cleaned], ["[EMAIL]", "[EMAIL]_2"])
        self.assertEqual(clean_events([first])[0]["caseId"], "[EMAIL]")

    def test_the_same_value_keeps_the_same_placeholder(self) -> None:
        event = envelope("chart_read", output={"a": EMAIL_LIKE, EMAIL_LIKE: EMAIL_LIKE})
        self.assertEqual(clean_event(event)["output"], {"a": "[EMAIL]", "[EMAIL]": "[EMAIL]"})

    def test_a_replacement_that_exposes_a_new_match_is_cleared_too(self) -> None:
        text = EMAIL_LIKE + "/" + "Users/" + "mockuser/case"
        self.assertEqual(redact_text(text), "[EMAIL][PATH]")
        event = envelope("chart_read", output={"x": text})
        self.assertTrue(validate([event])[0])
        self.assertEqual(validate([clean_event(event)])[0], [])

    def test_a_placeholder_never_collides_with_an_existing_id(self) -> None:
        events = [
            envelope("chart_read", case_id=EMAIL_LIKE, action="a"),
            envelope("chart_read", case_id="[EMAIL]", action="b"),
        ]
        cleaned = clean_events(events)
        self.assertEqual(len({event["caseId"] for event in cleaned}), 2)

    def test_paths_with_spaces_are_masked_whole(self) -> None:
        paths = (
            "/Users/" + "Jane Doe/secret.txt",
            "C:" + "\\Users\\Jane Doe\\Desktop\\patient.png",
        )
        for path in paths:
            with self.subTest(path=path):
                event = envelope("chart_read", output={"x": path})
                self.assertTrue(validate([event])[0])
                cleaned = clean_event(event)
                self.assertEqual(cleaned["output"]["x"], "[PATH]")
                self.assertEqual(validate([cleaned])[0], [])

    def test_structured_cookie_fields_are_masked(self) -> None:
        event = envelope(
            "chart_read", output={"headers": {"Cookie": "session" + "=" + "abc"}, "set-cookie": "sid" + "=" + "xyz"}
        )
        self.assertTrue(validate([event])[0])
        cleaned = clean_event(event)
        self.assertEqual(cleaned["output"]["headers"], {"Cookie": "[TOKEN]"})
        self.assertEqual(cleaned["output"]["set-cookie"], "[TOKEN]_2")
        self.assertEqual(validate([cleaned])[0], [])

    def test_a_masked_id_never_merges_with_a_literal_one(self) -> None:
        first = envelope("chart_read", case_id="id:" + EMAIL_LIKE, action="a-1")
        second = envelope("chart_read", case_id="id:[EMAIL]", action="a-2")
        cleaned = clean_events([first, second])
        self.assertEqual(len({event["caseId"] for event in cleaned}), 2)
        self.assertEqual(validate(cleaned)[0], [])

    def test_question_and_reply_survive(self) -> None:
        event = envelope("question_asked", input={"question": "哪里不舒服？"}, output={"reply": "咳嗽"})
        self.assertEqual(clean_event(event), event)


class ValidateRedactContractTests(unittest.TestCase):
    """Whatever ``validate`` rejects, ``redact`` must be able to remove, with one exception."""

    PROBLEMS = {
        "email": envelope("chart_read", action="a-1", output={"note": EMAIL_LIKE}),
        "phone": envelope("chart_read", action="a-2", output={"note": PHONE_LIKE}),
        "token": envelope("chart_read", action="a-3", output={"note": TOKEN_LIKE}),
        "private_key": envelope("chart_read", action="a-4", output={"note": PRIVATE_KEY_LIKE}),
        "personal_path": envelope("chart_read", action="a-5", output={"screenshot": PERSONAL_PATH_LIKE}),
        "identity": envelope("chart_read", action="a-6", output={"patientName": "某人"}),
        "raw_text": envelope("chart_read", action="a-7", output={"text": "raw page"}),
        "invalid_unicode": envelope("chart_read", action="a-8", output={"note": "bad " + LONE_SURROGATE}),
    }

    def test_cleaned_event_passes_validation(self) -> None:
        for kind, event in self.PROBLEMS.items():
            with self.subTest(kind=kind):
                self.assertTrue(validate([event])[0])
                self.assertEqual(validate([clean_event(event)])[0], [])

    def test_full_page_text_needs_a_structured_capture_not_redaction(self) -> None:
        event = envelope("chart_read", output={"page": "<" + "html>x</html>"})
        self.assertTrue(validate([event])[0])
        self.assertTrue(validate([clean_event(event)])[0])


class RedactCliTests(unittest.TestCase):
    def test_main_writes_redacted_jsonl(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source, target = Path(tmp) / "in.jsonl", Path(tmp) / "out.jsonl"
            write_jsonl(source, [envelope("chart_read", output={"note": EMAIL_LIKE})])
            self.assertEqual(run_cli("redact", str(source), "--output", str(target))[0], 0)
            events = load_jsonl(target)
        self.assertEqual(events[0]["output"]["note"], "[EMAIL]")

    def test_in_place_redaction_is_safe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            trace = Path(tmp) / "trace.jsonl"
            write_jsonl(trace, [envelope("chart_read", output={"note": EMAIL_LIKE})])
            self.assertEqual(run_cli("redact", str(trace), "--output", str(trace))[0], 0)
            events = load_jsonl(trace)
        self.assertEqual(events[0]["output"]["note"], "[EMAIL]")


class PlaceholderStabilityTests(unittest.TestCase):
    def test_a_suffix_never_collides_with_another_values_placeholder(self) -> None:
        first = "138" + "00138000_2"
        second = "139" + "00139000"
        cleaned = clean_events(
            [
                envelope("chart_read", case_id=first, action="a-1"),
                envelope("chart_read", case_id=second, action="a-2"),
            ]
        )
        ids = [event["caseId"] for event in cleaned]
        self.assertEqual(len(set(ids)), 2, ids)
        self.assertEqual(validate(cleaned)[0], [])

    def test_one_value_keeps_one_placeholder_when_a_literal_would_collide(self) -> None:
        phone = "138" + "00138000"
        event = {"caseId": phone, "output": "case:[PHONE]", "ref": "case:" + phone}
        cleaned = clean_events([event, {"caseId": phone}])
        self.assertEqual(cleaned[0]["caseId"], cleaned[1]["caseId"])
        self.assertEqual(cleaned[0]["ref"], "case:" + cleaned[0]["caseId"])
        self.assertEqual(cleaned[0]["output"], "case:[PHONE]")
        self.assertNotIn("00138000", json.dumps(cleaned))

    def test_a_list_of_cookie_values_is_masked_with_distinct_numbers(self) -> None:
        event = envelope("chart_read", output={"set-cookie": ["sid" + "=" + "abc", "theme" + "=" + "dark"]})
        cleaned = clean_event(event)
        self.assertEqual(cleaned["output"]["set-cookie"], ["[TOKEN]", "[TOKEN]_2"])


class RegressionSixTests(unittest.TestCase):
    def test_a_later_quoted_cookie_value_is_still_masked(self) -> None:
        note = "Cookie: " + "a" + "=" + "one; " + "sid" + "=" + chr(34) + "abc123" + chr(34)
        cleaned = clean_event(envelope("chart_read", output={"note": note}))
        self.assertNotIn("abc123", json.dumps(cleaned))
        self.assertEqual(validate([cleaned])[0], [])

    def test_a_quoted_path_does_not_swallow_the_rest_of_the_sentence(self) -> None:
        text = "复查 '" + "/" + "Users/" + "demo/id' 后，停用A药并复诊"
        self.assertEqual(redact_text(text), "复查 '[PATH]' 后，停用A药并复诊")

    def test_an_apostrophe_inside_a_user_name_stays_in_the_path(self) -> None:
        text = "/" + "Users/" + "O'Neil/charts"
        self.assertEqual(redact_text(text), "[PATH]")


class R3StructuredCookieRedactionTests(unittest.TestCase):
    def test_structured_cookie_shapes_redact_and_revalidate(self) -> None:
        token = "synthetic" + "TokenXY"
        event = envelope(
            "chart_read",
            output={
                "headers": {"Cookie": {"sid": token, "nested": {"id": token}}},
                "set-cookie": [["sid=" + token], {"name": "Cookie", "value": token}],
                "pairs": [["Cookie", "sid=" + token]],
                "objects": [{"key": "Cookie", "value": {"sid": token}}],
            },
        )
        self.assertTrue(validate([event])[0])
        cleaned = clean_event(event)
        self.assertNotIn(token, json.dumps(cleaned))
        self.assertEqual(validate([cleaned])[0], [])

    def test_redacted_cookie_numbers_stay_clean(self) -> None:
        event = envelope("chart_read", output={"headers": {"Cookie": {"sid": 12345}}})
        self.assertTrue(validate([event])[0])
        cleaned = clean_event(event)
        self.assertEqual(validate([cleaned])[0], [])

    def test_numeric_snapshot_fields_with_sensitive_content_are_refused(self) -> None:
        total = int("138" + "00138000")
        cases = [
            {"treatments": [{"name": "proc-alpha", "frequency": "单次", "total": total}]},
            {"prescriptions": [{"medication": "med-alpha", "dose": "138" + "00138000"}]},
        ]
        for snapshot in cases:
            with self.subTest(keys=list(snapshot)):
                event = envelope("chart_snapshot", output=snapshot)
                with self.assertRaisesRegex(ValueError, "refusing to redact"):
                    clean_event(event)


class R4RedactionTests(unittest.TestCase):
    def test_base64_padding_and_header_pair_shapes_redact_cleanly(self) -> None:
        token = "demo" + "VALUE="
        outputs = [
            {"Cookie": {"sid": token}},
            {"headers": ["Cookie", token]},
            {"headers": {"name": "Cookie", "value": token}},
            {"headers": [{"name": "Cookie", "value": True}]},
        ]
        for output in outputs:
            with self.subTest(output=list(output)):
                event = envelope("chart_read", output=output)
                self.assertTrue(validate([event])[0])
                cleaned = clean_event(event)
                self.assertNotIn(token, json.dumps(cleaned))
                self.assertEqual(validate([cleaned])[0], [])

    def test_header_objects_use_generic_key_cleanup(self) -> None:
        token = "synthetic" + "TokenXY"
        event = envelope(
            "chart_read",
            output={
                "headers": [
                    {
                        "name": "Cookie",
                        "value": "sid=" + "abc",
                        "patientName": "Demo",
                        "text": "X",
                        "Cookie": token,
                    }
                ]
            },
        )
        self.assertTrue(validate([event])[0])
        cleaned = clean_event(event)
        header = cleaned["output"]["headers"][0]
        self.assertNotIn("patientName", header)
        self.assertNotIn("text", header)
        self.assertNotEqual(header["value"], "sid=" + "abc")
        self.assertNotEqual(header["Cookie"], token)
        self.assertNotIn("Demo", json.dumps(cleaned))
        self.assertEqual(validate([cleaned])[0], [])

    def test_cookie_objects_drop_identity_and_text_keys(self) -> None:
        event = envelope(
            "chart_read",
            output={"Cookie": {"sid": "abc", "patientName": "Demo", "text": "raw", "nested": {"realName": "X"}}},
        )
        cleaned = clean_event(event)
        dumped = json.dumps(cleaned, ensure_ascii=False)
        self.assertNotIn("patientName", dumped)
        self.assertNotIn("realName", dumped)
        self.assertNotIn("raw", dumped)
        self.assertEqual(validate([cleaned])[0], [])

    def test_numeric_guard_is_scoped_to_chart_snapshots(self) -> None:
        event = envelope("chart_read", output={"total": {"note": EMAIL_LIKE}})
        cleaned = clean_event(event)
        self.assertNotIn(EMAIL_LIKE, json.dumps(cleaned))
        self.assertEqual(validate([cleaned])[0], [])
        snapshot = {
            "remainingSeconds": 100,
            "prescriptions": [],
            "treatments": [{"name": "p", "total": int("138" + "00138000")}],
        }
        with self.assertRaisesRegex(ValueError, "refusing to redact"):
            clean_event(envelope("chart_snapshot", output=snapshot))


if __name__ == "__main__":
    unittest.main()
