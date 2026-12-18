from __future__ import annotations

import unittest

from clinic_eval.failures import (
    CONTENT_HINTS,
    ERROR_CODE_FAILURES,
    HARNESS_FAILURES,
    RATE_LIMIT_WORDS,
    classify,
    classify_failure,
    failure_label,
    is_error_event,
)
from helpers import envelope


def failed(tool: str = "custom_tool", error: object = "something went wrong", **overrides: object) -> dict:
    """A failed event whose error text sits in ``output.error``."""
    return envelope(tool, status="failed", output={"error": error}, **overrides)  # type: ignore[arg-type]


class TaxonomyTests(unittest.TestCase):
    def test_codes_are_contiguous_and_every_mapped_code_exists(self) -> None:
        self.assertEqual(sorted(HARNESS_FAILURES), [f"E{number:02d}" for number in range(1, 15)])
        self.assertEqual(set(ERROR_CODE_FAILURES.values()), set(HARNESS_FAILURES))

    def test_every_content_hint_reaches_its_code(self) -> None:
        for code, words in CONTENT_HINTS:
            for word in words:
                with self.subTest(word=word):
                    self.assertEqual(classify_failure(failed(error=f"error: {word}")), code)
        for word in RATE_LIMIT_WORDS:
            with self.subTest(word=word):
                self.assertEqual(classify_failure(failed(error=word)), "E10")

    def test_label(self) -> None:
        self.assertEqual(failure_label("E05"), "E05 async_result_wait")
        self.assertEqual(failure_label("E99"), "E99")


class PrecedenceTests(unittest.TestCase):
    def test_explicit_tag_wins_and_reports_its_source(self) -> None:
        event = envelope(
            "results_read", failureId="E03", errorCode="RESULTS_PENDING", status="failed", output={"error": "timed out"}
        )
        self.assertEqual(classify(event), ("E03", "tagged", "tagged by harness"))

    def test_error_code_wins_over_content(self) -> None:
        event = failed(error="timed out", errorCode="RATE_LIMITED")
        self.assertEqual(classify(event).source, "error_code")
        self.assertEqual(classify(event).code, "E10")

    def test_unknown_failure_id_does_not_count_as_a_tag(self) -> None:
        event = failed(errorCode="RATE_LIMITED", failureId="E99")
        self.assertEqual(classify(event).code, "E10")
        self.assertEqual(classify(event).source, "error_code")

    def test_every_mapped_error_code(self) -> None:
        for code, expected in ERROR_CODE_FAILURES.items():
            with self.subTest(code=code):
                self.assertEqual(classify_failure(failed(errorCode=code)), expected)

    def test_budget_flag_is_a_case_level_fact_not_an_event_failure(self) -> None:
        self.assertIsNone(classify(envelope("case_submitted", output={"timeBudgetExhausted": True})))
        self.assertEqual(classify_failure(failed(errorCode="TIME_BUDGET_EXHAUSTED")), "E14")


class ContentTests(unittest.TestCase):
    def test_the_word_precedence_holds_across_error_fields(self) -> None:
        event = envelope(
            "catalog_search", status="failed", errorCode="CATALOG_ERROR", output={"error": "rate limit exceeded"}
        )
        self.assertEqual(classify(event), ("E10", "content", "matched 'rate limit' in output.error"))

    def test_successful_events_are_never_classified_by_content(self) -> None:
        reply = {"reply": "上次医院系统超时，没做成"}
        self.assertIsNone(classify(envelope("question_asked", input={"question": "哪里不舒服？"}, output=reply)))
        self.assertIsNone(classify(envelope("catalog_search", output={"items": [{"name": "目录甲"}]})))

    def test_only_the_error_text_is_read(self) -> None:
        event = envelope(
            "question_asked", status="failed", input={"question": "提交了吗"}, output={"error": "timed out"}
        )
        self.assertEqual(classify_failure(event), "E11")
        event = envelope("catalog_search", status="failed", output={"error": "bad input", "note": "目录里没有"})
        self.assertIsNone(classify(event))

    def test_a_timeout_depends_on_what_was_being_waited_for(self) -> None:
        self.assertEqual(classify_failure(failed("results_read", "wait timed out")), "E05")
        self.assertEqual(classify_failure(failed("question_asked", "wait timed out")), "E11")
        self.assertEqual(classify_failure(failed("chart_read", "wait timed out")), "E07")
        self.assertEqual(classify_failure(failed("chart_read", "等待超时")), "E07")

    def test_rate_limit_beats_timeout(self) -> None:
        self.assertEqual(classify_failure(failed("catalog_search", "rate limit, request timeout")), "E10")

    def test_specific_causes_beat_generic_keywords(self) -> None:
        self.assertEqual(classify_failure(failed(error="empty row blocks submit")), "E04")
        self.assertEqual(classify_failure(failed(error="ambiguous option")), "E03")
        self.assertEqual(classify_failure(failed(error="catalog search returned no result")), "E08")

    def test_error_text_may_sit_in_output_error_only(self) -> None:
        event = envelope("custom_tool", status="failed", errorCode=None, output={"error": "stale ref"})
        self.assertEqual(classify(event).evidence, "matched 'stale' in output.error")

    def test_unclassified_failure_is_left_unlabelled(self) -> None:
        self.assertIsNone(classify(failed(errorCode="SOMETHING_ELSE")))


class ErrorEventTests(unittest.TestCase):
    def test_fields_of_the_wrong_type_do_not_crash(self) -> None:
        self.assertIsNone(classify(failed(failureId=["E02"], errorCode={"code": 1})))
        self.assertIsNone(classify(envelope("chart_read", status=[], failureId={})))
        self.assertFalse(is_error_event(envelope("chart_read", status=[])))

    def test_is_error_event(self) -> None:
        self.assertTrue(is_error_event(envelope("chart_read", status="failed")))
        self.assertTrue(is_error_event(envelope("error")))
        self.assertFalse(is_error_event(envelope("chart_read", status="partial")))
        self.assertFalse(is_error_event(envelope("chart_read")))


class KeywordBoundaryTests(unittest.TestCase):
    def test_common_word_forms_still_classify(self) -> None:
        cases = [
            ("catalog_search", "CATALOG_ERROR", "rate limited", "E10"),
            ("question_asked", "CALL_FAILED", "TimeoutError", "E11"),
            ("catalog_search", "CALL_FAILED", "no results", "E08"),
            ("question_asked", "CALL_FAILED", "read_timeout", "E11"),
            ("catalog_search", "NO_RESULT", "x", "E08"),
        ]
        for tool, code, text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(classify_failure(failed(tool, text, errorCode=code)), expected)

    def test_a_refusal_code_does_not_hide_other_error_text(self) -> None:
        event = failed("catalog_search", "too many requests", errorCode="INVALID_INPUT")
        self.assertEqual(classify_failure(event), "E10")

    def test_camel_case_and_negated_forms(self) -> None:
        cases = [
            ("question_asked", "ReadTimeout", "E11"),
            ("question_asked", "ConnectTimeoutError", "E11"),
            ("question_asked", "catalog: ReadTimeout", "E11"),
        ]
        for tool, text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(classify_failure(failed(tool, text, errorCode="CALL_FAILED")), expected)
        negated = failed("question_asked", "non-empty response", errorCode="CALL_FAILED")
        self.assertIsNone(classify_failure(negated))

    def test_a_keyword_inside_a_longer_word_is_not_a_match(self) -> None:
        event = failed("catalog_search", "unexpected nonempty response", errorCode="CALL_FAILED")
        self.assertIsNone(classify_failure(event))


if __name__ == "__main__":
    unittest.main()
