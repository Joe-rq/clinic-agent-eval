from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from clinic_eval.common import load_jsonl, write_jsonl
from clinic_eval.redact import clean_event, redact_text
from clinic_eval.validate import validate
from helpers import EMAIL_LIKE, PERSONAL_PATH_LIKE, PHONE_LIKE, PRIVATE_KEY_LIKE, TOKEN_LIKE, envelope, run_cli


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

    def test_common_contact_details_and_credentials_are_replaced(self) -> None:
        text = f"mail {EMAIL_LIKE} phone {PHONE_LIKE} token {TOKEN_LIKE} path {PERSONAL_PATH_LIKE}"
        cleaned = redact_text(text)
        for secret in (EMAIL_LIKE, PHONE_LIKE, TOKEN_LIKE, PERSONAL_PATH_LIKE):
            self.assertNotIn(secret, cleaned)
        for placeholder in ("[EMAIL]", "[PHONE]", "[TOKEN]", "[PATH]"):
            self.assertIn(placeholder, cleaned)

    def test_private_key_block_is_removed_whole(self) -> None:
        self.assertEqual(redact_text("key:\n" + PRIVATE_KEY_LIKE + "\nend"), "key:\n[TOKEN]\nend")
        self.assertEqual(redact_text(PRIVATE_KEY_LIKE.split("\n")[0] + "\n" + "ZmFrZQ=="), "[TOKEN]")

    def test_identity_keys_are_removed_recursively(self) -> None:
        event = envelope(
            "chart_read", patientName="某人", output={"demographic": "x", "nested": [{"realName": "y", "value": 1}]}
        )
        cleaned = clean_event(event)
        self.assertNotIn("patientName", cleaned)
        self.assertEqual(cleaned["output"], {"nested": [{"value": 1}]})

    def test_question_and_reply_survive(self) -> None:
        event = envelope("question_asked", input={"question": "哪里不舒服？"}, output={"reply": "咳嗽"})
        self.assertEqual(clean_event(event), event)


class ValidateRedactContractTests(unittest.TestCase):
    """Whatever ``validate`` tells the user to redact, ``redact`` must be able to remove."""

    def test_cleaned_event_passes_validation(self) -> None:
        problems = {
            "email": envelope("chart_read", action="a-1", output={"note": EMAIL_LIKE}),
            "phone": envelope("chart_read", action="a-2", output={"note": PHONE_LIKE}),
            "token": envelope("chart_read", action="a-3", output={"note": TOKEN_LIKE}),
            "private_key": envelope("chart_read", action="a-4", output={"note": PRIVATE_KEY_LIKE}),
            "personal_path": envelope("chart_read", action="a-5", output={"screenshot": PERSONAL_PATH_LIKE}),
            "identity": envelope("chart_read", action="a-6", output={"patientName": "某人"}),
            "raw_text": envelope("chart_read", action="a-7", output={"text": "raw page"}),
        }
        for kind, event in problems.items():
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


if __name__ == "__main__":
    unittest.main()
