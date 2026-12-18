from __future__ import annotations

import unittest

from clinic_eval.analyze import summarize
from clinic_eval.report import _percent, _points, delta, fmt, format_duration, render
from helpers import chart, complete, envelope, issued, prescription, ts, valid_case


class FormatTests(unittest.TestCase):
    def test_fmt(self) -> None:
        self.assertEqual(fmt(None), "—")
        self.assertEqual(fmt(""), "—")
        self.assertEqual(fmt("a|b\nc"), "a\\|b<br>c")
        self.assertEqual(fmt("a\rb"), "ab")
        self.assertEqual(fmt(["x"]), '\\["x"\\]')

    def test_a_backslash_before_a_pipe_stays_inside_the_cell(self) -> None:
        self.assertEqual(fmt("a\\|b"), "a\\\\\\|b")

    def test_format_duration(self) -> None:
        self.assertEqual(format_duration(None), "—")
        self.assertEqual(format_duration(True), "—")
        self.assertEqual(format_duration(0), "0分00秒")
        self.assertEqual(format_duration(75.9), "1分15秒")

    def test_delta(self) -> None:
        self.assertEqual(delta(5, 4.5), "+0.5")
        self.assertEqual(delta(5, None), "—")
        self.assertEqual(delta(True, 1), "—")


class RenderTests(unittest.TestCase):
    def test_sections_and_case_row(self) -> None:
        snapshot = complete(
            tests=[{"name": "test-alpha", "status": "resulted", "result": "ok"}],
            diagnosis=[{"name": "dx-alpha", "certainty": "confirmed"}],
        )
        summary = summarize(valid_case(snapshot=snapshot), metadata={"agent": "scripted", "mode": "tools"})
        report = render(summary)
        for heading in (
            "## 1. 运行概览",
            "## 2. 病例概览",
            "## 3. 失效分类（工程轴）",
            "## 5. 时间消耗",
            "## 6. 证据边界",
        ):
            self.assertIn(heading, report)
        self.assertIn('| case-1 | 3 | 0分00秒 | 1 | 1 | 1 | \\["dx-alpha"\\] | 0 | 0 | 0 | 已提交 | 否 | 有 |', report)
        self.assertIn("| agent | scripted |", report)
        self.assertIn("| 交互模式 | tools |", report)
        self.assertIn("| 未记录到工程失效 | 0 |", report)
        self.assertNotIn("## 4. 计划与实际不一致", report)

    def test_failures_and_mismatches_are_listed_with_their_source(self) -> None:
        events = [
            envelope("question_asked", action="q-1", input={"question": "多久了？"}),
            envelope("catalog_search", action="c-1", status="failed", errorCode="RATE_LIMITED"),
            issued(prescription(frequency="每日3次")),
            envelope(
                "chart_snapshot", action="s-1", output=complete(prescriptions=[prescription(frequency="每日2次")])
            ),
            envelope("case_submitted", action="p-1"),
        ]
        report = render(summarize(events))
        self.assertIn("| E10 catalog_rate_limited | 1 |", report)
        self.assertIn("| E13 plan_state_mismatch | 1 |", report)
        self.assertIn("## 4. 计划与实际不一致（E13）", report)
        self.assertIn(
            "| case-1 | 2026-01-01T00:00:00.000Z | prescriptions_issued | frequency (row 0) | 每日3次 | 每日2次 |",
            report,
        )
        self.assertIn(
            "| case-1 | 2026-01-01T00:00:00.000Z | E10 catalog_rate_limited | catalog_search | 错误码 | RATE_LIMITED |",
            report,
        )
        self.assertIn("| E13 plan_state_mismatch | prescriptions_issued | 审计 |", report)

    def test_a_tagged_failure_is_labelled_as_such(self) -> None:
        events = [envelope("chart_read", action="c-1", failureId="E02"), *valid_case(snapshot=complete())]
        self.assertIn(
            "| E02 submit_state_unknown | chart_read | 显式标签 | tagged by harness |", render(summarize(events))
        )

    def test_exhausted_budget_shows_in_both_places(self) -> None:
        events = valid_case(snapshot=complete(timeBudgetExhausted=True))
        report = render(summarize(events))
        self.assertIn("| 已提交 | 是 | 有 |", report)
        self.assertIn("| E14 time_budget_exhausted | 1 |", report)

    def test_gaps_are_listed(self) -> None:
        events = [
            envelope("question_asked", action="q-1", ts=ts(0)),
            envelope("results_read", action="r-1", ts=ts(90)),
            envelope("chart_snapshot", action="s-1", ts=ts(91), output=complete()),
            envelope("case_submitted", action="p-1", ts=ts(92)),
        ]
        report = render(summarize(events))
        self.assertIn(
            "| case-1 | 2026-01-01T00:00:00+00:00 | 2026-01-01T00:01:30+00:00 | 90.0 | question_asked | results_read |",
            report,
        )

    def test_no_gaps_row(self) -> None:
        self.assertIn("| — | — | — | 0 | — | — |", render(summarize(valid_case(snapshot=complete()))))

    def test_empty_trace_does_not_show_a_perfect_completeness(self) -> None:
        report = render(summarize([]))
        self.assertIn("| 字段完整率 | — |", report)
        self.assertNotIn("100.00%", report)

    def test_baseline_columns(self) -> None:
        baseline = summarize([envelope("run_started", case_id=None)])
        summary = summarize([envelope("run_started", case_id=None), *valid_case(snapshot=complete())])
        report = render(summary, baseline)
        self.assertIn("| 指标 | 基线 | 本轮 | 变化 |", report)
        self.assertIn("| 事件总数 | 1 | 4 | +3 |", report)
        self.assertIn("| 病例数 | 0 | 1 | +1 |", report)
        self.assertIn("| 字段完整率 | 100.00% | 100.00% | +0.00pp |", report)
        self.assertIn("| agent | — | — | — |", report)

    def test_a_malformed_summary_is_rejected(self) -> None:
        good = summarize(valid_case(snapshot=complete()))
        bad_documents = [
            [],
            {},
            {"cases": {"a": None}},
            {**good, "schemaCompleteness": True},
            {**good, "cases": {"case-1": {"failures": [{"source": ["x"]}]}}},
            {**good, "cases": []},
        ]
        for document in bad_documents:
            with self.subTest(document=str(document)[:40]), self.assertRaises(ValueError):
                render(document)  # type: ignore[arg-type]
        with self.assertRaisesRegex(ValueError, "baseline"):
            render(good, baseline={})

    def test_case_ids_are_escaped_in_every_table(self) -> None:
        events = [
            *valid_case(snapshot=complete()),
            envelope("question_asked", action="x-1", status="failed", errorCode="RATE_LIMITED"),
        ]
        for event in events:
            event["caseId"] = "a|b\n# header"
        report = render(summarize(events))
        self.assertIn("a\\|b<br># header", report)
        self.assertNotIn("\n# header", report)

    def test_run_level_failures_are_listed(self) -> None:
        report = render(summarize([envelope("error", case_id=None, errorCode="RATE_LIMITED")]))
        self.assertIn(
            "| — | 2026-01-01T00:00:00.000Z | E10 catalog_rate_limited | error | 错误码 | RATE_LIMITED |", report
        )

    def test_huge_numbers_do_not_crash_the_overview(self) -> None:
        self.assertEqual(delta(10**400, 1), f"{10**400 - 1:+d}")
        self.assertEqual(delta(2**53 + 1, 0), "+9007199254740993")
        self.assertEqual(_percent(10**400), "—")
        self.assertEqual(_points(10**400, 1), "—")

    def test_incomplete_or_inconsistent_summaries_are_rejected(self) -> None:
        incomplete = {
            "eventCount": 1,
            "caseCount": 1,
            "errorCount": 0,
            "cases": {"x": {"submitted": "false"}},
            "failureCounts": {},
        }
        with self.assertRaises(ValueError):
            render(incomplete)
        good = summarize(valid_case(snapshot=complete()))
        with self.assertRaises(ValueError):
            render({**good, "caseCount": 3})
        bad = summarize([])
        bad["runFailures"] = [{"source": []}]
        with self.assertRaises(ValueError):
            render(bad)
        injected = summarize(valid_case(snapshot=complete()))
        injected["failureCounts"] = {"foo": "1\n## injected"}
        with self.assertRaises(ValueError):
            render(injected)

    def test_inconsistent_summaries_are_rejected(self) -> None:
        with_failure = summarize(valid_case(snapshot=chart()))
        self.assertEqual(with_failure["failureCounts"], {"E12": 1})
        with self.assertRaisesRegex(ValueError, "failureCounts does not match"):
            render({**with_failure, "failureCounts": {}})
        good = summarize(valid_case(snapshot=complete()))
        with self.assertRaises(ValueError):
            render({**good, "eventCount": 0.5})
        with self.assertRaises(ValueError):
            render({**good, "schemaCompleteness": {**good["schemaCompleteness"], "completeness": 1e308}})
        with self.assertRaises(ValueError):
            render({**good, "runFailures": [{}]})

    def test_cells_cannot_inject_markup(self) -> None:
        report = render(summarize([envelope("chart_read", case_id="![x](https://example.org/pixel)")]))
        self.assertNotIn("![x](", report)
        self.assertIn("!\\[x\\](https://example.org/pixel)", report)
        report = render(summarize([envelope("chart_read", case_id="<img src=https://example.org/pixel>")]))
        self.assertNotIn("<img", report)
        self.assertIn("&lt;img", report)

    def test_without_baseline_has_no_baseline_columns(self) -> None:
        report = render(summarize(valid_case(snapshot=complete())))
        self.assertIn("| 指标 | 数值 |", report)
        self.assertNotIn("基线", report)


class SummaryShapeTests(unittest.TestCase):
    def _summary(self) -> dict:
        return summarize(valid_case())

    def test_a_case_without_final_state_is_rejected(self) -> None:
        summary = self._summary()
        del summary["cases"]["case-1"]["finalState"]
        with self.assertRaisesRegex(ValueError, "finalState"):
            render(summary)

    def test_error_count_cannot_exceed_event_count(self) -> None:
        summary = self._summary()
        summary["errorCount"] = summary["eventCount"] + 1
        with self.assertRaisesRegex(ValueError, "errorCount exceeds"):
            render(summary)

    def test_case_event_counts_cannot_exceed_the_total(self) -> None:
        summary = self._summary()
        summary["cases"]["case-1"]["eventCount"] = summary["eventCount"] + 1
        with self.assertRaisesRegex(ValueError, "case eventCounts exceed"):
            render(summary)


class R3FormatTests(unittest.TestCase):
    def test_square_brackets_and_emphasis_are_always_escaped(self) -> None:
        self.assertEqual(fmt("[p]"), "\\[p\\]")
        self.assertEqual(fmt("[p] [q]"), "\\[p\\] \\[q\\]")
        self.assertEqual(fmt("[p][q]"), "\\[p\\]\\[q\\]")
        self.assertEqual(fmt("**bold** `code` ~strike~"), "\\*\\*bold\\*\\* \\`code\\` \\~strike\\~")
        self.assertEqual(fmt("a_b"), "a_b")
        self.assertEqual(fmt("_a"), "\\_a")
        self.assertEqual(fmt("[x](y)"), "\\[x\\](y)")


if __name__ == "__main__":
    unittest.main()
