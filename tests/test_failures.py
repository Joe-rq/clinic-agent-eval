from __future__ import annotations

import unittest

from helpers import envelope

from clinic_eval.failures import (
    CLINICAL_FAMILIES,
    ERROR_CODE_FAILURES,
    HARNESS_FAILURES,
    classify_failure,
    failure_label,
)


class TaxonomyTests(unittest.TestCase):
    def test_codes_are_contiguous_and_every_mapped_code_exists(self) -> None:
        self.assertEqual(sorted(HARNESS_FAILURES), [f"E{number:02d}" for number in range(1, 15)])
        self.assertEqual(set(ERROR_CODE_FAILURES.values()), set(HARNESS_FAILURES))
        self.assertEqual(len(CLINICAL_FAMILIES), 5)

    def test_label(self) -> None:
        self.assertEqual(failure_label("E05"), "E05 async_result_wait")
        self.assertEqual(failure_label("E99"), "E99")


class ClassifyTests(unittest.TestCase):
    def test_explicit_tag_wins_over_code_and_content(self) -> None:
        event = envelope(
            "results_read", failureId="E03", errorCode="RESULTS_PENDING", status="failed", output={"error": "timed out"}
        )
        self.assertEqual(classify_failure(event), "E03")

    def test_error_code_wins_over_content(self) -> None:
        event = envelope("chart_read", status="failed", errorCode="RATE_LIMITED", output={"error": "timed out"})
        self.assertEqual(classify_failure(event), "E10")

    def test_every_mapped_error_code(self) -> None:
        for code, expected in ERROR_CODE_FAILURES.items():
            with self.subTest(code=code):
                self.assertEqual(classify_failure(envelope("chart_read", status="failed", errorCode=code)), expected)

    def test_exhausted_budget_is_not_a_generic_timeout(self) -> None:
        event = envelope("case_submitted", output={"error": "timed out"}, timeBudgetExhausted=True)
        self.assertEqual(classify_failure(event), "E14")
        event = envelope(
            "case_submitted", status="failed", errorCode="TIME_BUDGET_EXHAUSTED", output={"error": "timed out"}
        )
        self.assertEqual(classify_failure(event), "E14")

    def test_result_wait_and_patient_reply_wait_are_separated(self) -> None:
        self.assertEqual(
            classify_failure(envelope("results_read", status="failed", output={"error": "wait timed out"})), "E05"
        )
        self.assertEqual(
            classify_failure(envelope("question_asked", status="failed", output={"error": "wait timed out"})), "E11"
        )
        self.assertEqual(
            classify_failure(envelope("chart_read", status="failed", output={"error": "wait timed out"})), "E07"
        )

    def test_content_fallbacks(self) -> None:
        cases = {
            "E01": {"error": "Stale ref: element is not connected"},
            "E02": {"error": "submit clicked twice, state unknown"},
            "E03": {"error": "ambiguous option"},
            "E04": {"error": "empty row blocks submit"},
            "E08": {"error": "catalog search returned no result"},
            "E05": {"error": "result not ready"},
            "E06": {"error": "score not available"},
        }
        for expected, output in cases.items():
            with self.subTest(expected=expected):
                self.assertEqual(classify_failure(envelope("custom_tool", status="failed", output=output)), expected)

    def test_rate_limit_and_timeout_by_content(self) -> None:
        self.assertEqual(
            classify_failure(envelope("catalog_search", status="failed", output={"error": "Rate limit exceeded"})),
            "E10",
        )
        self.assertEqual(
            classify_failure(envelope("catalog_search", status="failed", output={"error": "请求过于频繁"})), "E10"
        )
        self.assertEqual(classify_failure(envelope("custom_tool", status="success", output={"note": "ok"})), None)
        self.assertEqual(classify_failure(envelope("step_timeout", output={"error": "anything"})), "E07")

    def test_unclassified_failure_is_not_labelled_trace_incomplete(self) -> None:
        self.assertIsNone(classify_failure(envelope("custom_tool", status="failed", errorCode="SOMETHING_ELSE")))


if __name__ == "__main__":
    unittest.main()
