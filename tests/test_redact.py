from __future__ import annotations

import contextlib
import io
import tempfile
import unittest
from pathlib import Path

from helpers import EMAIL_LIKE, PERSONAL_PATH_LIKE, PHONE_LIKE, TOKEN_LIKE, envelope

from clinic_eval.common import load_jsonl, write_jsonl
from clinic_eval.redact import clean_event, main, redact_text


class RedactTests(unittest.TestCase):
    def test_raw_page_text_is_removed_but_question_is_kept(self) -> None:
        event = envelope(
            "question_asked",
            input={"question": "哪里不舒服？", "text": "raw page"},
            observation={"text": "full page", "fields": [{"i": 0, "value": "x"}]},
            before={"text": "before full page"},
            after={"text": "after full page"},
            output={"text": "output full page", "reply": "咳嗽"},
        )
        cleaned = clean_event(event)
        self.assertEqual(cleaned["input"]["question"], "哪里不舒服？")
        self.assertEqual(cleaned["output"]["reply"], "咳嗽")
        for key in ("observation", "before", "after", "input", "output"):
            self.assertNotIn("text", cleaned[key])
        self.assertEqual(cleaned["observation"]["fields"][0]["value"], "x")

    def test_top_level_text_survives_only_for_questions(self) -> None:
        self.assertEqual(clean_event(envelope("question_asked", text="哪里不舒服？"))["text"], "哪里不舒服？")
        self.assertNotIn("text", clean_event(envelope("chart_read", text="raw page")))

    def test_common_contact_details_are_replaced(self) -> None:
        text = f"mail {EMAIL_LIKE} phone {PHONE_LIKE} token {TOKEN_LIKE} path {PERSONAL_PATH_LIKE}"
        cleaned = redact_text(text)
        for secret in (EMAIL_LIKE, PHONE_LIKE, TOKEN_LIKE, PERSONAL_PATH_LIKE):
            self.assertNotIn(secret, cleaned)
        for placeholder in ("[EMAIL]", "[PHONE]", "[TOKEN]", "[PATH]"):
            self.assertIn(placeholder, cleaned)

    def test_identity_keys_are_removed_recursively(self) -> None:
        event = envelope(
            "chart_read", patientName="某人", output={"demographic": "x", "nested": [{"realName": "y", "value": 1}]}
        )
        cleaned = clean_event(event)
        self.assertNotIn("patientName", cleaned)
        self.assertEqual(cleaned["output"], {"nested": [{"value": 1}]})

    def test_main_writes_redacted_jsonl(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()):
            source, target = Path(tmp) / "in.jsonl", Path(tmp) / "out.jsonl"
            write_jsonl(source, [envelope("chart_read", output={"note": EMAIL_LIKE})])
            self.assertEqual(main([str(source), "--output", str(target)]), 0)
            events = load_jsonl(target)
        self.assertEqual(events[0]["output"]["note"], "[EMAIL]")


if __name__ == "__main__":
    unittest.main()
