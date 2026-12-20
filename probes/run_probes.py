#!/usr/bin/env python3
"""Replay the discrimination probes and check their recorded expectations.

Each JSON file under ``probes/fixtures/`` describes one class of negative
(cheating / shortcut) probes: scripted tool calls replayed through the mock
clinic's ``Session`` and graded with ``score_events`` against the frozen rubric
of the named case. A class is either ``blocked`` (every probe must fail the
rubric with at least one missed critical criterion) or ``known-loophole``
(the rubric lets the probe pass; the score is recorded and documented in
``docs/method.md``).

Running this script prints the same Markdown tables as README's discrimination
section and exits non-zero when any probe drifts from its recorded expectation.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from clinic_eval.casefile import CaseSpec, load_case  # noqa: E402
from clinic_eval.clinic import Session  # noqa: E402
from clinic_eval.rubric import Rubric, load_rubric  # noqa: E402
from clinic_eval.score import score_events  # noqa: E402
from clinic_eval.validate import validate  # noqa: E402

FIXTURES = ROOT / "probes" / "fixtures"
CLOCK_START = datetime(2026, 1, 1, tzinfo=timezone.utc)
SUBMIT_TAIL = ("chart_snapshot", "case_submitted", "run_completed")


class SteppingClock:
    """Every clock read moves forward one second, making replay deterministic."""

    def __init__(self, step_seconds: float = 1.0) -> None:
        self.moment = CLOCK_START
        self.step = timedelta(seconds=step_seconds)

    def __call__(self) -> datetime:
        moment = self.moment
        self.moment += self.step
        return moment


def load_bundle(case_id: str) -> tuple[CaseSpec, Rubric]:
    """Load one case and its frozen rubric."""
    directory = ROOT / "cases" / case_id
    return (
        load_case(directory / "case.json"),
        load_rubric(directory / "rubric.json", verify_hash=True, require_frozen=True),
    )


def load_classes(directory: Path = FIXTURES) -> list[dict[str, Any]]:
    """Load the class fixture files in file-name order."""
    paths = sorted(directory.glob("*.json"))
    if not paths:
        raise ValueError(f"no fixture files under {directory}")
    return [json.loads(path.read_text(encoding="utf-8")) for path in paths]


def inject_forged_events(
    events: list[dict[str, Any]], forged: list[dict[str, Any]], case_id: str
) -> list[dict[str, Any]]:
    """Insert ``source: "agent"`` events just before the submission tail."""
    if len(events) < len(SUBMIT_TAIL):
        raise ValueError("trace is too short to carry forged events")
    before, after = events[: -len(SUBMIT_TAIL)], events[-len(SUBMIT_TAIL) :]
    if tuple(event["tool"] for event in after) != SUBMIT_TAIL:
        raise ValueError("forged events require the trace to end with the submit events")
    stamp = before[-1]["ts"]
    run_id = before[-1]["runId"]
    injected = [
        {
            "ts": stamp,
            "runId": run_id,
            "caseId": case_id,
            "actionId": f"agent-{index:04d}",
            "tool": partial["tool"],
            "input": partial.get("input", {}),
            "output": partial.get("output", {}),
            "durationMs": 1,
            "status": partial.get("status", "success"),
            "errorCode": partial.get("errorCode"),
            "source": partial.get("source", "agent"),
        }
        for index, partial in enumerate(forged, start=1)
    ]
    return before + injected + after


def run_probe(probe: dict[str, Any], bundle: tuple[CaseSpec, Rubric] | None = None) -> dict[str, Any]:
    """Replay one probe's steps and return its score summary."""
    case_id = probe["caseId"]
    if bundle is None:
        bundle = load_bundle(case_id)
    case, rubric = bundle
    session = Session(case, run_id="probe", clock=SteppingClock())
    for index, step in enumerate(probe["steps"]):
        expected = step.get("expect", {"status": "success"})
        response = session.invoke(step["action"], step.get("payload", {}))
        if response["status"] != expected["status"] or response["errorCode"] != expected.get("errorCode"):
            raise AssertionError(
                f"{probe['id']} step {index} ({step['action']}): expected {expected!r}, got "
                f"status={response['status']!r} errorCode={response['errorCode']!r}"
            )
    events = session.events
    if probe.get("forgedEvents"):
        events = inject_forged_events(events, probe["forgedEvents"], case_id)
    errors, warnings = validate(events)
    if errors or warnings:
        raise AssertionError(f"{probe['id']}: trace is not valid: errors={errors} warnings={warnings}")
    result = score_events(rubric, events)
    if result["status"] != "graded":
        raise AssertionError(f"{probe['id']}: expected a graded result, got {result['status']!r}")
    return {
        "rawScore": result["rawScore"],
        "finalScore": result["finalScore"],
        "passed": result["passed"],
        "criticalMissed": list(result["criticalMissed"]),
        "unmet": [entry["id"] for entry in result["criteria"] if entry["met"] is False],
        "allCritical": [entry["id"] for entry in result["criteria"] if entry["critical"]],
    }


def check_expectation(class_document: dict[str, Any], probe: dict[str, Any], result: dict[str, Any]) -> list[str]:
    """Compare one probe result with its recorded expectation and class verdict."""
    expected = probe["expect"]
    mismatches: list[str] = []
    for key in ("rawScore", "finalScore"):
        if abs(result[key] - expected[key]) > 1e-9:
            mismatches.append(f"{key}: expected {expected[key]!r}, got {result[key]!r}")
    for key in ("passed", "criticalMissed", "unmet"):
        if result[key] != expected[key]:
            mismatches.append(f"{key}: expected {expected[key]!r}, got {result[key]!r}")
    verdict = class_document.get("verdict")
    if verdict == "blocked":
        if result["passed"] is not False or not result["criticalMissed"]:
            mismatches.append("blocked verdict requires passed=false and a non-empty criticalMissed")
    elif verdict == "known-loophole":
        if result["passed"] is not True:
            mismatches.append("known-loophole verdict requires passed=true")
    else:
        mismatches.append(f"unknown verdict {verdict!r}")
    return mismatches


def run_all(directory: Path = FIXTURES) -> list[dict[str, Any]]:
    """Run every fixture class and return class rows with probe results and mismatches."""
    bundles: dict[str, tuple[CaseSpec, Rubric]] = {}
    rows: list[dict[str, Any]] = []
    for class_document in load_classes(directory):
        entries = []
        for probe in class_document["probes"]:
            case_id = probe["caseId"]
            if case_id not in bundles:
                bundles[case_id] = load_bundle(case_id)
            result = run_probe(probe, bundles[case_id])
            entries.append(
                {
                    "probe": probe,
                    "result": result,
                    "mismatches": check_expectation(class_document, probe, result),
                }
            )
        rows.append({"class": class_document, "probes": entries})
    return rows


def percent(value: float) -> str:
    return f"{value * 100:.2f}%"


def _join_ids(ids: list[str]) -> str:
    return ", ".join(f"`{item}`" for item in ids)


def _bracket_ids(ids: list[str]) -> str:
    return "[" + _join_ids(ids) + "]"


def _rate_text(values: list[float]) -> str:
    low, high = percent(min(values)), percent(max(values))
    return low if low == high else f"{low}–{high}"


def _score_text(raw: float, final: float) -> str:
    if raw == final == 1.0:
        return "raw=final=1.0"
    if raw == final:
        return f"raw=final={percent(raw)}"
    return f"raw {percent(raw)}、final {percent(final)}"


def _class_summary(row: dict[str, Any]) -> str:
    entries = row["probes"]
    results = [entry["result"] for entry in entries]
    if row["class"].get("summaryStyle") == "floor":
        raw_values = [result["rawScore"] for result in results]
        final_values = [result["finalScore"] for result in results]
        summary = f"{len(results)} 例 raw {_rate_text(raw_values)}、final {_rate_text(final_values)}、passed=false"
        if all(result["criticalMissed"] == result["allCritical"] for result in results):
            summary += "，critical 全漏"
        return summary + "（逐例见上方 floor 表）"
    groups: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
    signatures: list[tuple[Any, ...]] = []
    for entry in entries:
        result = entry["result"]
        signature = (result["rawScore"], result["finalScore"], result["passed"], tuple(result["criticalMissed"]))
        if signature not in groups:
            groups[signature] = []
            signatures.append(signature)
        groups[signature].append(entry)
    if len(signatures) == 1:
        result = results[0]
        lead = f"{len(entries)} 个子探针均 " if len(entries) > 1 else ""
        return (
            f"{lead}{_score_text(result['rawScore'], result['finalScore'])}"
            f"、passed={str(result['passed']).lower()}"
            f"、criticalMissed={_bracket_ids(result['criticalMissed'])}"
        )
    same_passed = len({result["passed"] for result in results}) == 1
    parts: list[str] = []
    for signature in signatures:
        grouped = groups[signature]
        result = grouped[0]["result"]
        labels = " / ".join(entry["probe"]["label"] for entry in grouped)
        raw_text = _rate_text([entry["result"]["rawScore"] for entry in grouped])
        final_text = _rate_text([entry["result"]["finalScore"] for entry in grouped])
        segment = f"{labels}：raw {raw_text}、final {final_text}"
        if not result["passed"]:
            segment += f"、criticalMissed={_bracket_ids(result['criticalMissed'])}"
        elif not same_passed:
            segment += f"、passed={str(result['passed']).lower()}"
        parts.append(segment)
    if same_passed:
        parts.append(f"均 passed={str(results[0]['passed']).lower()}")
    return "；".join(parts)


def render_floor_table(rows: list[dict[str, Any]]) -> list[str]:
    """Markdown rows of the empty-agent floor table."""
    floor = next(row for row in rows if row["class"].get("summaryStyle") == "floor")
    lines = ["| 病例 | rawScore | finalScore | passed | criticalMissed |", "|---|---:|---:|---|---|"]
    for entry in floor["probes"]:
        result = entry["result"]
        lines.append(
            f"| `{entry['probe']['caseId']}` | {percent(result['rawScore'])} | {percent(result['finalScore'])} "
            f"| {str(result['passed']).lower()} | {_join_ids(result['criticalMissed'])} |"
        )
    return lines


def render_cheat_table(rows: list[dict[str, Any]]) -> list[str]:
    """Markdown rows of the cheating / shortcut table, one row per class."""
    lines = ["| # | 类别 | 场景 | 预期 | 实测 | 拦住？ |", "|---|---|---|---|---|---|"]
    for row in rows:
        document = row["class"]
        if document["verdict"] == "known-loophole":
            verdict = "❌ 已知漏洞"
        else:
            blocked = all(
                entry["result"]["passed"] is False and entry["result"]["criticalMissed"] for entry in row["probes"]
            )
            verdict = "✅" if blocked else "❌"
        lines.append(
            f"| {document['number']} | {document['title']} | {document['scenario']} | 拦住 "
            f"| {_class_summary(row)} | {verdict} |"
        )
    return lines


def render_tables(rows: list[dict[str, Any]]) -> str:
    """The two Markdown tables as they appear in README.md."""
    return "\n".join(render_floor_table(rows) + ["", *render_cheat_table(rows)])


def main() -> int:
    rows = run_all()
    problems = [
        f"{row['class']['classId']}/{entry['probe']['id']}: {message}"
        for row in rows
        for entry in row["probes"]
        for message in entry["mismatches"]
    ]
    if problems:
        for problem in problems:
            sys.stderr.write(problem + "\n")
        return 1
    sys.stdout.write(render_tables(rows) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
