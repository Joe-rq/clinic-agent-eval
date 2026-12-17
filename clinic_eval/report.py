"""Render a trace summary as a Markdown retrospective."""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .common import load_json
from .failures import failure_label


def fmt(value: Any) -> str:
    """Format a cell; lists and objects are shown as JSON, pipes and newlines are escaped."""
    if value in (None, ""):
        return "—"
    if isinstance(value, (list, dict)):
        value = json.dumps(value, ensure_ascii=False)
    return str(value).replace("|", "\\|").replace("\n", "<br>")


def format_duration(seconds: Any) -> str:
    if not isinstance(seconds, (int, float)):
        return "—"
    total = int(seconds)
    return f"{total // 60}分{total % 60:02d}秒"


def delta(current: Any, baseline: Any) -> str:
    if not isinstance(current, (int, float)) or not isinstance(baseline, (int, float)):
        return "—"
    return f"{current - baseline:+.4f}".rstrip("0").rstrip(".")


def _percent(value: Any) -> str:
    return "—" if not isinstance(value, (int, float)) else f"{value * 100:.2f}%"


def _points(current: Any, baseline: Any) -> str:
    if not isinstance(current, (int, float)) or not isinstance(baseline, (int, float)):
        return "—"
    return f"{(current - baseline) * 100:+.2f}pp"


def _metrics(summary: dict[str, Any]) -> list[tuple[str, Any, Callable[[Any], str], Callable[[Any, Any], str] | None]]:
    completeness = summary.get("schemaCompleteness") or {}
    metadata = summary.get("metadata") or {}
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


def render(summary: dict[str, Any], baseline: dict[str, Any] | None = None) -> str:
    """Return the Markdown report for one summary, optionally against a baseline summary."""
    cases: dict[str, Any] = summary.get("cases") or {}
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
    lines += [f"| {failure_label(code)} | {count} |" for code, count in failure_counts.items()]
    if not failure_counts:
        lines.append("| 未记录到工程失效 | 0 |")

    failure_rows = [
        f"| {case_id} | {fmt(failure.get('ts'))} | {failure_label(str(failure.get('failureId')))} | "
        f"{fmt(failure.get('tool'))} | {'推断' if failure.get('inferred') else '显式'} | {fmt(failure.get('reason'))} |"
        for case_id, case in cases.items()
        for failure in case.get("failures", [])
    ]
    if failure_rows:
        lines += ["", "| 病例 | 时间 | 失效 | 事件 | 来源 | 原因 |", "|---|---|---|---|---|---|", *failure_rows]

    mismatch_rows = [
        f"| {case_id} | {fmt(mismatch.get('ts'))} | {fmt(mismatch.get('tool'))} | {fmt(mismatch.get('field'))} | "
        f"{fmt(mismatch.get('expected'))} | {fmt(mismatch.get('actual'))} |"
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
                f"| {fmt(case_id)} | {fmt(gap.get('from'))} | {fmt(gap.get('to'))} | {gap.get('seconds')} | "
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
        prog="clinic-eval report", description="Render a Markdown retrospective from a trace summary"
    )
    parser.add_argument("summary", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--baseline", type=Path, help="Optional baseline summary.json for deltas")
    args = parser.parse_args(argv)
    baseline = load_json(args.baseline) if args.baseline else None
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(render(load_json(args.summary), baseline), encoding="utf-8")
    print(json.dumps({"output": str(args.output)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
