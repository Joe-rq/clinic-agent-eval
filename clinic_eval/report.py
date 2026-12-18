"""Render a trace summary as a Markdown retrospective."""

from __future__ import annotations

import argparse
import json
import re
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import PROG
from .analyze import _clip, _dict_items
from .common import emit_json, ensure_distinct_output, is_number, load_json, write_text
from .failures import failure_label
from .schema import RESULTED

# How a failure was identified, from the most to the least direct evidence.
SOURCE_LABELS = {"tagged": "显式标签", "error_code": "错误码", "content": "内容", "audit": "审计"}


def fmt(value: Any) -> str:
    """Format a cell; lists and objects are shown as JSON.

    Table-breaking characters are escaped, HTML is neutralised, and no image
    or link markup can take shape: a cell is text, never markup.
    """
    if value in (None, ""):
        return "—"
    if isinstance(value, (list, dict)):
        value = json.dumps(value, ensure_ascii=False)
    # Backslashes first: otherwise a literal ``\|`` would let the ``|`` split the cell.
    text = str(value).replace("\\", "\\\\")
    # Escape Markdown punctuation so a cell renders as text: emphasis, code
    # spans and strikethrough cannot take shape. Underscores are escaped only
    # at word boundaries (intraword ``_`` never starts emphasis in Markdown).
    text = text.replace("`", "\\`").replace("*", "\\*").replace("~", "\\~")
    text = re.sub(r"(?<![A-Za-z0-9])_|_(?![A-Za-z0-9])", r"\\_", text)
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    text = text.replace("|", "\\|").replace("\r", "").replace("\n", "<br>")
    return text.replace("[", "\\[").replace("]", "\\]")


def format_duration(seconds: Any) -> str:
    if not is_number(seconds):
        return "—"
    total = int(seconds)
    return f"{total // 60}分{total % 60:02d}秒"


def delta(current: Any, baseline: Any) -> str:
    if not is_number(current) or not is_number(baseline):
        return "—"
    if isinstance(current, int) and isinstance(baseline, int):
        # Exact: a float would round a large integer difference.
        return f"{current - baseline:+d}"
    try:
        return f"{current - baseline:+.4f}".rstrip("0").rstrip(".")
    except OverflowError:  # an integer too large for a float
        return "—"


def _percent(value: Any) -> str:
    if not is_number(value):
        return "—"
    try:
        return f"{value * 100:.2f}%"
    except OverflowError:
        return "—"


def _points(current: Any, baseline: Any) -> str:
    if not is_number(current) or not is_number(baseline):
        return "—"
    try:
        return f"{(current - baseline) * 100:+.2f}pp"
    except OverflowError:
        return "—"


def _metrics(summary: dict[str, Any]) -> list[tuple[str, Any, Callable[[Any], str], Callable[[Any, Any], str] | None]]:
    completeness = summary.get("schemaCompleteness") or {}
    metadata = summary.get("metadata") if isinstance(summary.get("metadata"), dict) else {}
    return [
        ("事件总数", summary.get("eventCount", 0), fmt, delta),
        ("病例数", summary.get("caseCount", 0), fmt, delta),
        ("失败事件数", summary.get("errorCount", 0), fmt, delta),
        ("字段完整率", completeness.get("completeness"), _percent, _points),
        ("零时长事件率", completeness.get("zeroDurationRate"), _percent, _points),
        ("agent", metadata.get("agent"), fmt, None),
        ("交互模式", metadata.get("mode"), fmt, None),
    ]


def _overview(summary: dict[str, Any], baseline: dict[str, Any] | None) -> list[str]:
    lines: list[str] = ["## 1. 运行概览", ""]
    metrics = _metrics(summary)
    if baseline is None:
        lines += ["| 指标 | 数值 |", "|---|---:|"]
        lines += [f"| {label} | {render(value)} |" for label, value, render, _ in metrics]
        return lines
    lines += ["| 指标 | 基线 | 本轮 | 变化 |", "|---|---:|---:|---:|"]
    baseline_metrics = {label: value for label, value, _, _ in _metrics(baseline)}
    for label, value, render, change in metrics:
        before = baseline_metrics.get(label)
        lines.append(f"| {label} | {render(before)} | {render(value)} | {change(value, before) if change else '—'} |")
    return lines


def _mismatch_field(mismatch: dict[str, Any]) -> str:
    """``field`` with its archived row, so two rows with the same field can be told apart."""
    field = str(mismatch.get("field"))
    return f"{field} (row {mismatch['row']})" if "row" in mismatch else field


_CASE_NUMBERS = (
    "eventCount",
    "questionCount",
    "questionAttemptCount",
    "testsOrdered",
    "testsResulted",
    "prescriptionCount",
    "treatmentCount",
    "instructionsLength",
)
_CASE_BOOLS = ("submitted", "timeBudgetExhausted", "hasSnapshot")


def _nonneg_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _check_records(items: Any, where: str, required: tuple[str, ...] = ()) -> None:
    """A list of records (failures, mismatches, gaps); ``required`` fields must be strings."""
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise ValueError(f"{where} must be a list of objects")
    for record in items:
        for key in required:
            if not isinstance(record.get(key), str):
                raise ValueError(f"{where}: {key} must be a string")
        for key in ("ts", "reason", "field"):
            if key in record and record[key] is not None and not isinstance(record[key], str):
                raise ValueError(f"{where}: {key} must be a string")


def check_summary(summary: Any, what: str) -> None:
    """Raise ``ValueError`` unless ``summary`` has the shape ``analyze`` writes.

    A report built from a wrong document (an empty config, say) would look
    like a real run of zeros; better to say what is missing or inconsistent.
    """
    if not isinstance(summary, dict):
        raise ValueError(f"{what}: expected an object")
    for key in ("eventCount", "caseCount", "errorCount"):
        if not _nonneg_int(summary.get(key)):
            raise ValueError(f"{what}: {key} must be a nonnegative integer")
    cases = summary.get("cases")
    if not isinstance(cases, dict):
        raise ValueError(f"{what}: cases must be an object")
    if summary["caseCount"] != len(cases):
        raise ValueError(f"{what}: caseCount does not match the number of cases")
    for case_id, case in cases.items():
        where = f"{what}: cases[{case_id!r}]"
        if not isinstance(case, dict):
            raise ValueError(f"{where} must be an object")
        for key in _CASE_NUMBERS:
            if not _nonneg_int(case.get(key)):
                raise ValueError(f"{where}.{key} must be a nonnegative integer")
        for key in _CASE_BOOLS:
            if not isinstance(case.get(key), bool):
                raise ValueError(f"{where}.{key} must be a boolean")
        if case.get("spanSeconds") is not None and not is_number(case.get("spanSeconds")):
            raise ValueError(f"{where}.spanSeconds must be a number or null")
        if not isinstance(case.get("diagnosis"), list):
            raise ValueError(f"{where}.diagnosis must be a list")
        if not isinstance(case.get("questions"), list):
            raise ValueError(f"{where}.questions must be a list")
        final_state = case.get("finalState")
        if final_state is not None and not isinstance(final_state, dict):
            raise ValueError(f"{where}.finalState must be an object or null")
        if (final_state is not None) != case["hasSnapshot"]:
            raise ValueError(f"{where}.hasSnapshot does not match finalState")
        if final_state is not None and not final_state:
            raise ValueError(f"{where}.finalState must not be empty")
        _check_records(case.get("failures"), f"{where}.failures", ("failureId", "tool", "source"))
        _check_records(case.get("planStateMismatches"), f"{where}.planStateMismatches", ("field",))
        _check_records(case.get("gapsGe60s"), f"{where}.gapsGe60s", ("from", "to"))
        for gap in case["gapsGe60s"]:
            if not is_number(gap.get("seconds")):
                raise ValueError(f"{where}.gapsGe60s: seconds must be a number")
        if case["questionCount"] > case["questionAttemptCount"]:
            raise ValueError(f"{where}: questionCount exceeds questionAttemptCount")
        if case["questionAttemptCount"] > case["eventCount"]:
            raise ValueError(f"{where}: questionAttemptCount exceeds eventCount")
        minimum_events = case["questionAttemptCount"] + int(case["submitted"]) + int(case["hasSnapshot"])
        if minimum_events > case["eventCount"]:
            raise ValueError(f"{where}: eventCount is too small for the questions, submission, and snapshot")
        if len(case["questions"]) != case["questionAttemptCount"]:
            raise ValueError(f"{where}: questions does not match questionAttemptCount")
        for position, question in enumerate(case["questions"]):
            if (
                not isinstance(question, dict)
                or set(question) != {"ts", "question"}
                or not isinstance(question.get("question"), str)
                or (question.get("ts") is not None and not isinstance(question.get("ts"), str))
            ):
                raise ValueError(f"{where}.questions[{position}] has an invalid record shape")
        if case["testsResulted"] > case["testsOrdered"]:
            raise ValueError(f"{where}: testsResulted exceeds testsOrdered")
        if final_state is None:
            if (
                case["testsOrdered"] != 0
                or case["testsResulted"] != 0
                or case["diagnosis"] != []
                or case["prescriptionCount"] != 0
                or case["treatmentCount"] != 0
                or case["instructionsLength"] != 0
            ):
                raise ValueError(f"{where}: a case without a snapshot must have zero chart statistics")
        else:
            tests = _dict_items(final_state.get("tests"))
            expected_ordered = len(tests)
            expected_resulted = sum(item.get("status") == RESULTED for item in tests)
            if case["testsOrdered"] != expected_ordered or case["testsResulted"] != expected_resulted:
                raise ValueError(f"{where}: test counts do not match finalState")
            expected_diagnosis = [_clip(item.get("name")) for item in _dict_items(final_state.get("diagnosis"))]
            if json.dumps(case["diagnosis"], sort_keys=True, ensure_ascii=False) != json.dumps(
                expected_diagnosis, sort_keys=True, ensure_ascii=False
            ):
                raise ValueError(f"{where}: diagnosis does not match finalState")
            if case["prescriptionCount"] != len(_dict_items(final_state.get("prescriptions"))):
                raise ValueError(f"{where}: prescriptionCount does not match finalState")
            if case["treatmentCount"] != len(_dict_items(final_state.get("treatments"))):
                raise ValueError(f"{where}: treatmentCount does not match finalState")
            if case["instructionsLength"] != len(str(final_state.get("instructions") or "")):
                raise ValueError(f"{where}: instructionsLength does not match finalState")
    failure_counts = summary.get("failureCounts")
    if not isinstance(failure_counts, dict) or not all(
        isinstance(key, str) and _nonneg_int(count) for key, count in failure_counts.items()
    ):
        raise ValueError(f"{what}: failureCounts must map codes to nonnegative integers")
    completeness = summary.get("schemaCompleteness")
    if not isinstance(completeness, dict):
        raise ValueError(f"{what}: schemaCompleteness must be an object")
    if "completeEvents" not in completeness or not _nonneg_int(completeness.get("completeEvents")):
        raise ValueError(f"{what}: schemaCompleteness.completeEvents must be a nonnegative integer")
    if completeness["completeEvents"] > summary["eventCount"]:
        raise ValueError(f"{what}: schemaCompleteness.completeEvents exceeds eventCount")
    for key in ("completeness", "zeroDurationRate"):
        if key not in completeness:
            raise ValueError(f"{what}: schemaCompleteness.{key} is missing")
        value = completeness.get(key)
        if summary["eventCount"] == 0:
            if value is not None:
                raise ValueError(f"{what}: schemaCompleteness.{key} must be null for an empty run")
        elif not is_number(value) or not 0 <= value <= 1:
            raise ValueError(f"{what}: schemaCompleteness.{key} must be a ratio between 0 and 1")
    if summary["eventCount"] > 0:
        try:
            expected = round(completeness["completeEvents"] / summary["eventCount"], 4)
            zero_rate = completeness["zeroDurationRate"]
            zero_count = round(zero_rate * summary["eventCount"])
            zero_ok = (
                0 <= zero_count <= summary["eventCount"] and round(zero_count / summary["eventCount"], 4) == zero_rate
            )
        except (OverflowError, TypeError, ValueError):
            raise ValueError(f"{what}: schemaCompleteness counts cannot be checked") from None
        if not is_number(completeness["completeness"]) or completeness["completeness"] != expected:
            raise ValueError(f"{what}: schemaCompleteness.completeness does not match completeEvents/eventCount")
        if not zero_ok:
            raise ValueError(
                f"{what}: schemaCompleteness.zeroDurationRate cannot come from {summary['eventCount']} events"
            )
    if "runFailures" not in summary:
        raise ValueError(f"{what}: runFailures is missing")
    _check_records(summary["runFailures"], f"{what}: runFailures", ("failureId", "tool", "source"))
    counted: Counter[str] = Counter()
    for case in cases.values():
        for failure in case["failures"]:
            counted[failure["failureId"]] += 1
    for failure in summary["runFailures"]:
        counted[failure["failureId"]] += 1
    if dict(counted) != failure_counts:
        raise ValueError(f"{what}: failureCounts does not match the failure records")
    if summary["errorCount"] > summary["eventCount"]:
        raise ValueError(f"{what}: errorCount exceeds eventCount")
    if sum(case["eventCount"] for case in cases.values()) > summary["eventCount"]:
        raise ValueError(f"{what}: case eventCounts exceed eventCount")


def render(summary: dict[str, Any], baseline: dict[str, Any] | None = None) -> str:
    """Return the Markdown report for one summary, optionally against a baseline summary."""
    check_summary(summary, "summary")
    if baseline is not None:
        check_summary(baseline, "baseline")
    cases: dict[str, Any] = summary["cases"]
    lines: list[str] = [
        "# 临床问诊 Agent 评测复盘",
        "",
        "> 本报告由 trace 自动生成：工程失效来自事件分类，病历终态来自 `chart_snapshot`。"
        "它不替代逐条 rubric 评分，临床失效不在本报告里猜测。",
        "",
        *_overview(summary, baseline),
        "",
        "## 2. 病例概览",
        "",
        "| 病例 | 事件数 | 跨度 | 问诊数 | 已开检查 | 已出结果 | 诊断 | 处方数 | 治疗数 | 嘱托字数 | "
        "提交 | 预算耗尽 | 快照 |",
        "|---|---:|---:|---:|---:|---:|---|---:|---:|---:|---|---|---|",
    ]
    for case_id, case in cases.items():
        lines.append(
            f"| {fmt(case_id)} | {case.get('eventCount', 0)} | {format_duration(case.get('spanSeconds'))} | "
            f"{case.get('questionCount', 0)} | {case.get('testsOrdered', 0)} | {case.get('testsResulted', 0)} | "
            f"{fmt(case.get('diagnosis'))} | {case.get('prescriptionCount', 0)} | {case.get('treatmentCount', 0)} | "
            f"{case.get('instructionsLength', 0)} | {'已提交' if case.get('submitted') else '未提交'} | "
            f"{'是' if case.get('timeBudgetExhausted') else '否'} | {'有' if case.get('hasSnapshot') else '无'} |"
        )

    lines += ["", "## 3. 失效分类（工程轴）", "", "| 失效 | 次数 |", "|---|---:|"]
    failure_counts: dict[str, Any] = summary.get("failureCounts") or {}
    lines += [f"| {fmt(failure_label(code))} | {count} |" for code, count in failure_counts.items()]
    if not failure_counts:
        lines.append("| 未记录到工程失效 | 0 |")

    failure_rows = [
        f"| {fmt(case_id)} | {fmt(failure.get('ts'))} | {fmt(failure_label(str(failure.get('failureId'))))} | "
        f"{fmt(failure.get('tool'))} | {SOURCE_LABELS.get(failure.get('source'), '—')} | {fmt(failure.get('reason'))} |"
        for case_id, case in cases.items()
        for failure in case.get("failures", [])
    ]
    failure_rows += [
        f"| — | {fmt(failure.get('ts'))} | {fmt(failure_label(str(failure.get('failureId'))))} | "
        f"{fmt(failure.get('tool'))} | {SOURCE_LABELS.get(failure.get('source'), '—')} | {fmt(failure.get('reason'))} |"
        for failure in summary.get("runFailures") or []
    ]
    if failure_rows:
        lines += ["", "| 病例 | 时间 | 失效 | 事件 | 来源 | 原因 |", "|---|---|---|---|---|---|", *failure_rows]

    mismatch_rows = [
        f"| {fmt(case_id)} | {fmt(mismatch.get('ts'))} | {fmt(mismatch.get('tool'))} | "
        f"{fmt(_mismatch_field(mismatch))} | {fmt(mismatch.get('expected'))} | {fmt(mismatch.get('actual'))} |"
        for case_id, case in cases.items()
        for mismatch in case.get("planStateMismatches", [])
    ]
    if mismatch_rows:
        lines += [
            "",
            "## 4. 计划与实际不一致（E13）",
            "",
            "以 `chart_snapshot` 为准，不以 agent 的输入为准。",
            "",
            "| 病例 | 时间 | 工具 | 字段 | 计划 | 归档 |",
            "|---|---|---|---|---|---|",
            *mismatch_rows,
        ]

    lines += ["", "## 5. 时间消耗", "", "| 病例 | 起 | 止 | 秒数 | 前一动作 | 后一动作 |", "|---|---|---|---:|---|---|"]
    gap_found = False
    for case_id, case in cases.items():
        for gap in case.get("gapsGe60s", []):
            gap_found = True
            lines.append(
                f"| {fmt(case_id)} | {fmt(gap.get('from'))} | {fmt(gap.get('to'))} | {fmt(gap.get('seconds'))} | "
                f"{fmt(gap.get('fromTool'))} | {fmt(gap.get('toTool'))} |"
            )
    if not gap_found:
        lines.append("| — | — | — | 0 | — | — |")

    lines += [
        "",
        "## 6. 证据边界",
        "",
        "- 病历终态以 `chart_snapshot` 为准，agent 的输入与自述不作为终态证据；",
        "- 没有快照就被提交的病例，真实状态事后无法还原，记为 E09；",
        "- 长间隔不一定都是浪费，可能包含必要的异步等待，需要结合事件内容复核；",
        "- 工程失效少不等于临床质量高；临床失效（感知 / 判断 / 执行 / 保真 / 能力）由 rubric 评分给出；",
        "- 未被任何规则命中的失败事件只计入失败事件数，不强行归类。",
        "",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog=f"{PROG} report", description="Render a Markdown retrospective from a trace summary"
    )
    parser.add_argument("summary", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--baseline", type=Path, help="Optional baseline summary.json for deltas")
    args = parser.parse_args(argv)
    inputs = [args.summary] + ([args.baseline] if args.baseline is not None else [])
    ensure_distinct_output(args.output, *inputs)
    baseline = load_json(args.baseline) if args.baseline is not None else None
    if args.baseline is not None and baseline is None:
        raise ValueError("baseline must be a summary object, not null")
    write_text(args.output, render(load_json(args.summary), baseline))
    emit_json({"output": str(args.output)})
    return 0
