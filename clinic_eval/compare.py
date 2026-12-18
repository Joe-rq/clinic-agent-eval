"""Compare two score results or two trace summaries as a Markdown delta table.

Both inputs must be the same kind of document: either two ``score`` results or
two ``analyze`` summaries. A score comparison pairs criteria by id and warns
when the rubric hash or the case differs, because such results are not a
paired comparison.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

from . import PROG
from .common import emit_json, ensure_distinct_output, is_number, load_json, write_text
from .failures import failure_label
from .privacy import safe_mask
from .report import check_summary, fmt
from .report import delta as delta_text
from .score import check_score_result

SCORE_KIND = "score"
SUMMARY_KIND = "summary"

_CASE_METRICS = (
    ("eventCount", "事件数"),
    ("spanSeconds", "跨度秒数"),
    ("questionCount", "问诊数"),
    ("questionAttemptCount", "问诊尝试"),
    ("testsOrdered", "已开检查"),
    ("testsResulted", "已出结果"),
    ("prescriptionCount", "处方数"),
    ("treatmentCount", "治疗数"),
    ("instructionsLength", "嘱托字数"),
)


def _kind(document: Any, what: str) -> str:
    if not isinstance(document, dict):
        raise ValueError(f"{what}: expected an object")
    if "scoreVersion" in document:
        return SCORE_KIND
    if "eventCount" in document or "cases" in document:
        return SUMMARY_KIND
    raise ValueError(f"{what}: not a score result or a trace summary")


def _ratio(value: Any) -> str:
    if value is None:
        return "—"
    if not is_number(value):
        return fmt(value)
    try:
        return f"{value * 100:.2f}%"
    except OverflowError:
        return "—"


def _ratio_delta(current: Any, baseline: Any) -> str:
    if not is_number(current) or not is_number(baseline):
        return "—"
    try:
        return f"{(current - baseline) * 100:+.2f}pp"
    except OverflowError:
        return "—"


def _number_cell(value: Any) -> str:
    return fmt(value)


def _num_delta(current: Any, baseline: Any) -> str:
    if current is None or baseline is None:
        return "—"
    return delta_text(current, baseline)


def _met_text(entry: dict[str, Any] | None) -> str:
    if entry is None:
        return "—"
    met = entry.get("met")
    if met is None:
        return "未定"
    return "满足" if met else "未满足"


def _met_change(before: dict[str, Any] | None, after: dict[str, Any] | None) -> str:
    if before is None or after is None:
        return "—"
    left, right = before.get("met"), after.get("met")
    if not isinstance(left, bool) or not isinstance(right, bool):
        return "—"
    if left == right:
        return "—"
    return "改善" if right else "退化"


def _list_change(before: Any, after: Any) -> str:
    if not isinstance(before, list) or not isinstance(after, list):
        return "—"
    added = sorted(set(after) - set(before))
    removed = sorted(set(before) - set(after))
    if not added and not removed:
        return "—"
    parts = [f"+{fmt(item)}" for item in added] + [f"-{fmt(item)}" for item in removed]
    return " ".join(parts)


def _render_score(baseline: dict[str, Any], current: dict[str, Any]) -> tuple[str, bool, list[str]]:
    warnings: list[str] = []
    if baseline["rubricHash"] != current["rubricHash"]:
        warnings.append("rubric hash 不同：两次结果不是同一版评分标准，逐条对比只能按 id 对齐")
    if baseline["caseId"] != current["caseId"]:
        warnings.append("病例不同：两次结果不是同一病例，配对比较不成立")
    comparable = baseline["rubricHash"] == current["rubricHash"] and baseline["caseId"] == current["caseId"]
    lines = ["# 评分对比", ""]
    for label, result in (("基线", baseline), ("本轮", current)):
        lines.append(
            f"- {label}：rubric {fmt(result['rubricId'])} v{result['rubricVersion']} · "
            f"hash {result['rubricHash'][:12]} · 病例 {fmt(result['caseId'])} · "
            f"run {fmt(result.get('runId'))} · 状态 {fmt(result['status'])}"
            + (f"（{fmt(result.get('reason'))}）" if result.get("reason") else "")
        )
    lines += ["", "## 总体", "", "| 指标 | 基线 | 本轮 | 变化 |", "|---|---:|---:|---:|"]
    for key, label in (
        ("status", "状态"),
        ("rawScore", "rawScore"),
        ("finalScore", "finalScore"),
        ("passed", "passed"),
        ("criticalMissed", "criticalMissed"),
        ("metWeight", "metWeight"),
        ("totalWeight", "totalWeight"),
    ):
        before, after = baseline.get(key), current.get(key)
        if key in ("rawScore", "finalScore", "metWeight", "totalWeight"):
            change = _num_delta(after, before)
        elif key == "criticalMissed":
            change = _list_change(before, after)
        elif isinstance(before, bool) or isinstance(after, bool):
            change = "—" if before == after else f"{fmt(before)} → {fmt(after)}"
        else:
            change = "—"
        lines.append(f"| {label} | {fmt(before)} | {fmt(after)} | {change} |")
    lines += [
        "",
        "## 逐条判据",
        "",
        "| 判据 | 标题 | 权重 | critical | 基线 | 本轮 | 变化 |",
        "|---|---|---:|---|---|---|---|",
    ]
    base_map = {entry["id"]: entry for entry in baseline["criteria"]}
    cur_map = {entry["id"]: entry for entry in current["criteria"]}
    order = [entry["id"] for entry in baseline["criteria"]]
    order += [entry["id"] for entry in current["criteria"] if entry["id"] not in base_map]
    for identifier in order:
        before, after = base_map.get(identifier), cur_map.get(identifier)
        source = after or before
        assert source is not None
        lines.append(
            f"| {fmt(identifier)} | {fmt(source.get('title'))} | {fmt(source.get('weight'))} | "
            f"{fmt(source.get('critical'))} | {_met_text(before)} | {_met_text(after)} | "
            f"{_met_change(before, after)} |"
        )
    if warnings:
        lines += ["", "## 警告", ""] + [f"- {fmt(text)}" for text in warnings]
    lines.append("")
    return "\n".join(lines), comparable, warnings


def _render_summary(baseline: dict[str, Any], current: dict[str, Any]) -> tuple[str, bool, list[str]]:
    warnings: list[str] = []
    base_cases, cur_cases = baseline["cases"], current["cases"]
    if set(base_cases) != set(cur_cases):
        missing = sorted(set(base_cases) - set(cur_cases))
        extra = sorted(set(cur_cases) - set(base_cases))
        detail = []
        if missing:
            detail.append(f"仅基线有 {missing}")
        if extra:
            detail.append(f"仅本轮有 {extra}")
        warnings.append("病例集合不同：" + "；".join(detail))
    comparable = not warnings
    lines = ["# 运行摘要对比", ""]
    for label, summary in (("基线", baseline), ("本轮", current)):
        metadata = summary.get("metadata") if isinstance(summary.get("metadata"), dict) else {}
        lines.append(
            f"- {label}：agent {fmt(metadata.get('agent'))} · 模式 {fmt(metadata.get('mode'))} · "
            f"{summary['caseCount']} 个病例 · {summary['eventCount']} 个事件"
        )
    base_failures = baseline.get("failureCounts") or {}
    cur_failures = current.get("failureCounts") or {}
    failure_total_before = sum(base_failures.values())
    failure_total_after = sum(cur_failures.values())
    base_completeness = baseline.get("schemaCompleteness") or {}
    cur_completeness = current.get("schemaCompleteness") or {}
    lines += ["", "## 总体", "", "| 指标 | 基线 | 本轮 | 变化 |", "|---|---:|---:|---:|"]
    for label, before, after in (
        ("事件总数", baseline["eventCount"], current["eventCount"]),
        ("病例数", baseline["caseCount"], current["caseCount"]),
        ("失败事件数", baseline["errorCount"], current["errorCount"]),
        ("工程失效总数", failure_total_before, failure_total_after),
    ):
        lines.append(f"| {label} | {fmt(before)} | {fmt(after)} | {_num_delta(after, before)} |")
    for label, key in (("字段完整率", "completeness"), ("零时长事件率", "zeroDurationRate")):
        before, after = base_completeness.get(key), cur_completeness.get(key)
        lines.append(f"| {label} | {_ratio(before)} | {_ratio(after)} | {_ratio_delta(after, before)} |")
    lines += ["", "## 失效分类", "", "| 失效 | 基线 | 本轮 | 变化 |", "|---|---:|---:|---:|"]
    codes = sorted(set(base_failures) | set(cur_failures))
    if not codes:
        lines.append("| 未记录到工程失效 | 0 | 0 | — |")
    for code in codes:
        before, after = base_failures.get(code, 0), cur_failures.get(code, 0)
        lines.append(f"| {fmt(failure_label(code))} | {before} | {after} | {_num_delta(after, before)} |")
    lines += [
        "",
        "## 病例对比",
        "",
        "| 病例 | 指标 | 基线 | 本轮 | 变化 |",
        "|---|---|---:|---:|---:|",
    ]
    order = list(base_cases) + [case for case in cur_cases if case not in base_cases]
    for case_id_value in order:
        before_case = base_cases.get(case_id_value)
        after_case = cur_cases.get(case_id_value)
        for key, label in _CASE_METRICS:
            before = before_case.get(key) if before_case is not None else None
            after = after_case.get(key) if after_case is not None else None
            lines.append(
                f"| {fmt(case_id_value)} | {label} | {_number_cell(before)} | {_number_cell(after)} | "
                f"{_num_delta(after, before)} |"
            )
        for key, label in (
            ("submitted", "已提交"),
            ("timeBudgetExhausted", "预算耗尽"),
            ("hasSnapshot", "有快照"),
        ):
            before = before_case.get(key) if before_case is not None else None
            after = after_case.get(key) if after_case is not None else None
            change = "—" if before == after else f"{_bool_text(before)} → {_bool_text(after)}"
            lines.append(f"| {fmt(case_id_value)} | {label} | {_bool_text(before)} | {_bool_text(after)} | {change} |")
        for key, label in (("failures", "工程失效数"), ("planStateMismatches", "计划不一致数")):
            before = before_case.get(key) if before_case is not None else None
            after = after_case.get(key) if after_case is not None else None
            before_count = len(before) if isinstance(before, list) else None
            after_count = len(after) if isinstance(after, list) else None
            lines.append(
                f"| {fmt(case_id_value)} | {label} | {fmt(before_count)} | {fmt(after_count)} | "
                f"{_num_delta(after_count, before_count)} |"
            )
    if warnings:
        lines += ["", "## 警告", ""] + [f"- {fmt(text)}" for text in warnings]
    lines.append("")
    return "\n".join(lines), comparable, warnings


def _bool_text(value: Any) -> str:
    if value is True:
        return "是"
    if value is False:
        return "否"
    return "—"


def _criteria_signature(document: dict[str, Any]) -> list[tuple[Any, ...]]:
    return [
        (
            entry["id"],
            entry["title"],
            entry["category"],
            entry["clinicalImpact"],
            entry["taskCentrality"],
            entry["weight"],
            entry["critical"],
        )
        for entry in document["criteria"]
    ]


def _first_condition(entry: dict[str, Any]) -> tuple[Any, Any] | None:
    evidence = entry.get("evidence")
    if not isinstance(evidence, list) or not evidence or not isinstance(evidence[0], dict):
        return None
    return evidence[0].get("kind"), evidence[0].get("target")


def _check_same_rubric(baseline: dict[str, Any], current: dict[str, Any]) -> None:
    """Two results with the same rubric hash must describe the same rubric."""
    if baseline["rubricHash"] != current["rubricHash"]:
        return
    for key in ("rubricId", "rubricVersion", "caseId"):
        if baseline[key] != current[key]:
            raise ValueError(f"score results share a rubricHash but disagree on {key}")
    if _criteria_signature(baseline) != _criteria_signature(current):
        raise ValueError("score results share a rubricHash but disagree on criteria")
    for before, after in zip(baseline["criteria"], current["criteria"], strict=True):
        left, right = _first_condition(before), _first_condition(after)
        if left is not None and right is not None and left != right:
            raise ValueError(
                "score results share a rubricHash but disagree on the first evaluated condition "
                f"of criterion {before['id']!r}"
            )


def compare_documents(baseline: Any, current: Any) -> tuple[str, str, bool, list[str]]:
    """Compare two loaded documents; returns ``(kind, markdown, comparable, warnings)``."""
    kind = _kind(baseline, "baseline")
    other = _kind(current, "current")
    if kind != other:
        raise ValueError("cannot compare a score result with a trace summary")
    if kind == SCORE_KIND:
        check_score_result(baseline, "baseline")
        check_score_result(current, "current")
        _check_same_rubric(baseline, current)
        markdown, comparable, warnings = _render_score(baseline, current)
    else:
        check_summary(baseline, "baseline")
        check_summary(current, "current")
        markdown, comparable, warnings = _render_summary(baseline, current)
    return kind, markdown, comparable, warnings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog=f"{PROG} compare", description="Compare two score results or two trace summaries"
    )
    parser.add_argument("baseline", type=Path)
    parser.add_argument("current", type=Path)
    parser.add_argument("--output", type=Path, help="Write the Markdown delta table; without it, print to stdout")
    args = parser.parse_args(argv)
    if args.output is not None:
        ensure_distinct_output(args.output, args.baseline, args.current)
    baseline = load_json(args.baseline)
    current = load_json(args.current)
    kind, markdown, comparable, warnings = compare_documents(baseline, current)
    if args.output is None:
        sys.stdout.write(markdown.encode("utf-8", "backslashreplace").decode("utf-8"))
        return 0
    if args.output.is_symlink():
        raise ValueError("--output must not be a symbolic link")
    ensure_distinct_output(args.output, args.baseline, args.current)
    write_text(args.output, markdown)
    emit_json(
        {
            "output": safe_mask(str(args.output)),
            "kind": kind,
            "comparable": comparable,
            "warnings": len(warnings),
        }
    )
    return 0
