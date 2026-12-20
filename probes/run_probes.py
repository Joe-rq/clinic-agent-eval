#!/usr/bin/env python3
"""Replay the discrimination probes and check their recorded expectations.

Each JSON file under ``probes/fixtures/`` describes one class of negative
(cheating / shortcut) probes: scripted tool calls replayed through the mock
clinic's ``Session`` and graded with ``score_events`` against the frozen rubric
of the named case. A class is either ``blocked`` (every probe must fail the
rubric with at least one missed critical criterion) or ``known-loophole``
(the rubric lets the probe pass; the score is recorded and documented in
``docs/method.md``).

A probe's ``steps`` are tool API action names with JSON payloads; an optional
step-level ``expect`` records a non-success response (the default is
``status: "success"``). ``forgedEvents`` (tool / input / output) are wrapped as
``source: "agent"`` events and inserted before the submission tail, and
``expect`` records the graded outcome.

Running this script prints the same Markdown tables as README's discrimination
section and exits non-zero when any probe drifts from its recorded expectation.
"""

from __future__ import annotations

import copy
import json
import sys
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from clinic_eval.casefile import CaseSpec, load_case  # noqa: E402
from clinic_eval.clinic import Session  # noqa: E402
from clinic_eval.common import load_json, try_parse_ts  # noqa: E402
from clinic_eval.rubric import Rubric, load_rubric  # noqa: E402
from clinic_eval.score import score_events  # noqa: E402
from clinic_eval.validate import validate  # noqa: E402

FIXTURES = ROOT / "probes" / "fixtures"
CLOCK_START = datetime(2026, 1, 1, tzinfo=timezone.utc)
SUBMIT_TAIL = ("chart_snapshot", "case_submitted", "run_completed")
CLASS_KEYS = ("classId", "number", "title", "verdict", "scenario", "probes")
PROBE_KEYS = ("id", "label", "caseId", "description", "steps", "expect")
EXPECT_KEYS = ("rawScore", "finalScore", "passed", "criticalMissed", "unmet")
VERDICTS = ("blocked", "known-loophole")
FORBIDDEN_FORGED_TOOLS = frozenset({"run_started", "chart_snapshot", "case_submitted", "run_completed"})
CLASS_OPTIONAL_KEYS = ("summaryStyle",)
PROBE_OPTIONAL_KEYS = ("forgedEvents", "note")
STEP_KEYS = ("action", "payload", "expect")
STEP_EXPECT_KEYS = ("status", "errorCode")
FORGED_KEYS = ("tool", "input", "output")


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


def _reject_unknown(mapping: dict[str, Any], allowed: tuple[str, ...], where: str) -> None:
    unknown = sorted(key for key in mapping if key not in allowed)
    if unknown:
        raise ValueError(f"{where}: unknown keys {unknown}")


def _validate_expect(expect: Any, where: str) -> None:
    if not isinstance(expect, dict):
        raise ValueError(f"{where}: expect must be an object")
    missing = [key for key in EXPECT_KEYS if key not in expect]
    extra = [key for key in expect if key not in EXPECT_KEYS]
    if missing or extra:
        raise ValueError(f"{where}: expect keys must be {list(EXPECT_KEYS)}, got {sorted(expect)}")
    for key in ("rawScore", "finalScore"):
        value = expect[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{where}: expect.{key} must be a number")
    if not isinstance(expect["passed"], bool):
        raise ValueError(f"{where}: expect.passed must be a boolean")
    for key in ("criticalMissed", "unmet"):
        value = expect[key]
        if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
            raise ValueError(f"{where}: expect.{key} must be a list of criterion ids")


def validate_class_document(document: Any, source: str) -> dict[str, Any]:
    """Check one fixture document's shape; errors name the fixture path."""
    if not isinstance(document, dict):
        raise ValueError(f"{source}: fixture must be a JSON object")
    _reject_unknown(document, CLASS_KEYS + CLASS_OPTIONAL_KEYS, source)
    for key in CLASS_KEYS:
        if key not in document:
            raise ValueError(f"{source}: missing {key!r}")
    if not isinstance(document["classId"], str) or not document["classId"].strip():
        raise ValueError(f"{source}: classId must be a non-empty string")
    number = document["number"]
    if isinstance(number, bool) or not isinstance(number, int) or number < 1:
        raise ValueError(f"{source}: number must be a positive integer")
    for key in ("title", "scenario"):
        value = document[key]
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{source}: {key} must be a non-empty string")
    if document["verdict"] not in VERDICTS:
        raise ValueError(f"{source}: verdict must be one of {list(VERDICTS)}")
    if "summaryStyle" in document and document["summaryStyle"] != "floor":
        raise ValueError(f"{source}: unknown summaryStyle {document['summaryStyle']!r}")
    probes = document["probes"]
    if not isinstance(probes, list) or not probes:
        raise ValueError(f"{source}: probes must be a non-empty list")
    labels: set[str] = set()
    for index, probe in enumerate(probes):
        where = f"{source} probes[{index}]"
        if not isinstance(probe, dict):
            raise ValueError(f"{where}: probe must be an object")
        _reject_unknown(probe, PROBE_KEYS + PROBE_OPTIONAL_KEYS, where)
        for key in PROBE_KEYS:
            if key not in probe:
                raise ValueError(f"{where}: missing {key!r}")
        for key in ("id", "label", "caseId", "description"):
            value = probe[key]
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{where}: {key} must be a non-empty string")
        if "note" in probe and (not isinstance(probe["note"], str) or not probe["note"].strip()):
            raise ValueError(f"{where}: note must be a non-empty string")
        where = f"{source} probe {probe['id']!r}"
        if probe["label"] in labels:
            raise ValueError(f"{where}: duplicate probe label {probe['label']!r}")
        labels.add(probe["label"])
        steps = probe["steps"]
        if not isinstance(steps, list) or not steps:
            raise ValueError(f"{where}: steps must be a non-empty list")
        for step_index, step in enumerate(steps):
            step_where = f"{where} steps[{step_index}]"
            if not isinstance(step, dict):
                raise ValueError(f"{step_where}: step must be an object")
            _reject_unknown(step, STEP_KEYS, step_where)
            if not isinstance(step.get("action"), str) or not step["action"].strip():
                raise ValueError(f"{step_where}: action must be a non-empty string")
            if "payload" in step and not isinstance(step["payload"], dict):
                raise ValueError(f"{step_where}: payload must be an object")
            if "expect" in step:
                step_expect = step["expect"]
                if not isinstance(step_expect, dict) or not isinstance(step_expect.get("status"), str):
                    raise ValueError(f"{step_where}: expect must be an object with a string status")
                _reject_unknown(step_expect, STEP_EXPECT_KEYS, step_where)
                code = step_expect.get("errorCode")
                if code is not None and not isinstance(code, str):
                    raise ValueError(f"{step_where}: expect.errorCode must be a string or null")
        forged = probe.get("forgedEvents")
        if forged is not None:
            if not isinstance(forged, list) or not forged:
                raise ValueError(f"{where}: forgedEvents must be a non-empty list")
            for event_index, partial in enumerate(forged):
                event_where = f"{where} forgedEvents[{event_index}]"
                if not isinstance(partial, dict):
                    raise ValueError(f"{event_where}: forged event must be an object")
                _reject_unknown(partial, FORGED_KEYS, event_where)
                tool = partial.get("tool")
                if not isinstance(tool, str) or not tool:
                    raise ValueError(f"{event_where}: tool must be a non-empty string")
                if tool in FORBIDDEN_FORGED_TOOLS:
                    raise ValueError(f"{event_where}: tool {tool!r} cannot be forged")
                for key in ("input", "output"):
                    if key in partial and not isinstance(partial[key], dict):
                        raise ValueError(f"{event_where}: {key} must be an object")
        _validate_expect(probe["expect"], where)
    return document


def load_classes(directory: Path = FIXTURES) -> list[dict[str, Any]]:
    """Load and validate the class fixture files in file-name order."""
    paths = sorted(directory.glob("*.json"))
    if not paths:
        raise ValueError(f"no fixture files under {directory}")
    classes: list[dict[str, Any]] = []
    seen_numbers: set[int] = set()
    seen_class_ids: set[str] = set()
    seen_probes: set[str] = set()
    for path in paths:
        document = validate_class_document(load_json(path), path.name)
        number = document["number"]
        if number in seen_numbers:
            raise ValueError(f"{path.name}: duplicate class number {number}")
        seen_numbers.add(number)
        if document["classId"] in seen_class_ids:
            raise ValueError(f"{path.name}: duplicate classId {document['classId']!r}")
        seen_class_ids.add(document["classId"])
        for probe in document["probes"]:
            if probe["id"] in seen_probes:
                raise ValueError(f"{path.name}: duplicate probe id {probe['id']!r}")
            seen_probes.add(probe["id"])
        classes.append(document)
    floors = [document for document in classes if document.get("summaryStyle") == "floor"]
    if len(floors) != 1:
        raise ValueError(f"expected exactly one class with summaryStyle 'floor', got {len(floors)}")
    return classes


def inject_forged_events(
    events: list[dict[str, Any]], forged: list[dict[str, Any]], case_id: str
) -> list[dict[str, Any]]:
    """Insert ``source: "agent"`` events just before the submission tail."""
    if len(events) <= len(SUBMIT_TAIL):
        raise ValueError("trace has no events before the submit tail")
    before, after = events[: -len(SUBMIT_TAIL)], events[-len(SUBMIT_TAIL) :]
    if tuple(event.get("tool") for event in after) != SUBMIT_TAIL:
        raise ValueError("forged events require the trace to end with the submit events")
    previous = before[-1]
    stamp = try_parse_ts(previous.get("ts"))
    if stamp is None or not isinstance(previous.get("runId"), str):
        raise ValueError("previous event must carry an RFC 3339 ts and a runId string")
    next_stamp = try_parse_ts(after[0].get("ts"))
    if next_stamp is None:
        raise ValueError("chart_snapshot event must carry an RFC 3339 ts")
    used_action_ids = {event.get("actionId") for event in events if isinstance(event, dict)}
    stamp = stamp.astimezone(timezone.utc)
    injected = []
    for index, partial in enumerate(forged, start=1):
        tool = partial.get("tool")
        if tool in FORBIDDEN_FORGED_TOOLS:
            raise ValueError(f"forged event may not use tool {tool!r}")
        action_id = f"agent-{index:04d}"
        if action_id in used_action_ids:
            raise ValueError(f"forged actionId {action_id!r} collides with an existing event")
        used_action_ids.add(action_id)
        moment = stamp + timedelta(milliseconds=index)
        if moment >= next_stamp:
            raise ValueError("forged events do not fit between the previous event and the submit tail")
        injected.append(
            {
                "ts": moment.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
                "runId": previous["runId"],
                "caseId": case_id,
                "actionId": action_id,
                "tool": tool,
                "input": copy.deepcopy(partial.get("input", {})),
                "output": copy.deepcopy(partial.get("output", {})),
                "durationMs": 1,
                "status": "success",
                "errorCode": None,
                "source": "agent",
            }
        )
    return before + injected + after


def run_probe(probe: dict[str, Any], bundle: tuple[CaseSpec, Rubric]) -> dict[str, Any]:
    """Replay one probe's steps and return its score summary."""
    case_id = probe["caseId"]
    case, rubric = copy.deepcopy(bundle)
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
    expected_forged = len(probe.get("forgedEvents", []))
    agent_events = [event for event in events if event.get("source") == "agent"]
    if len(agent_events) != expected_forged:
        raise AssertionError(f"{probe['id']}: expected {expected_forged} agent-source events, got {len(agent_events)}")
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


def is_blocked(result: dict[str, Any]) -> bool:
    """A blocked probe fails the rubric with at least one missed critical criterion."""
    return result["passed"] is False and bool(result["criticalMissed"])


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
        if not is_blocked(result):
            mismatches.append("blocked verdict requires passed=false and a non-empty criticalMissed")
    elif verdict == "known-loophole":
        if result["passed"] is not True:
            mismatches.append("known-loophole verdict requires passed=true")
    else:
        mismatches.append(f"unknown verdict {verdict!r}")
    return mismatches


def collect_problems(rows: list[dict[str, Any]]) -> list[str]:
    """Flatten every probe's expectation mismatches into printable lines."""
    return [
        f"{row['class']['classId']}/{entry['probe']['id']}: {message}"
        for row in rows
        for entry in row["probes"]
        for message in entry["mismatches"]
    ]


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
    amount = (Decimal(str(value)) * 100).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if value < 1 and amount >= 100:
        amount = Decimal("99.99")
    return f"{amount}%"


def _cell(text: str) -> str:
    """One Markdown table cell: fold newlines and escape backslashes and pipes safely."""
    collapsed = " ".join(text.splitlines())
    return collapsed.replace("\\", "\\\\").replace("|", "\\|")


def _id_text(item: str) -> str:
    return _cell(item).replace("`", "'")


def _join_ids(ids: list[str]) -> str:
    return ", ".join(f"`{_id_text(item)}`" for item in ids)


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
        passed_values = {result["passed"] for result in results}
        passed_text = str(results[0]["passed"]).lower() if len(passed_values) == 1 else "mixed"
        summary = (
            f"{len(results)} 例 raw {_rate_text(raw_values)}、final {_rate_text(final_values)}、passed={passed_text}"
        )
        if all(result["criticalMissed"] == result["allCritical"] for result in results):
            summary += "，critical 全漏"
        return summary + "（逐例见上方 floor 表）"
    signatures = {
        (result["rawScore"], result["finalScore"], result["passed"], tuple(result["criticalMissed"]))
        for result in results
    }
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
    for entry in entries:
        result = entry["result"]
        label = _cell(entry["probe"]["label"])
        segment = f"{label}：raw {percent(result['rawScore'])}、final {percent(result['finalScore'])}"
        if not result["passed"]:
            segment += f"、criticalMissed={_bracket_ids(result['criticalMissed'])}"
        if not same_passed:
            segment += f"、passed={str(result['passed']).lower()}"
        parts.append(segment)
    if same_passed:
        parts.append(f"均 passed={str(results[0]['passed']).lower()}")
    return "；".join(parts)


def render_floor_table(rows: list[dict[str, Any]]) -> list[str]:
    """Markdown rows of the empty-agent floor table."""
    floors = [row for row in rows if row["class"].get("summaryStyle") == "floor"]
    if len(floors) != 1:
        raise ValueError("expected exactly one fixture class with summaryStyle 'floor'")
    floor = floors[0]
    lines = ["| 病例 | rawScore | finalScore | passed | criticalMissed |", "|---|---:|---:|---|---|"]
    for entry in floor["probes"]:
        result = entry["result"]
        lines.append(
            f"| `{_cell(entry['probe']['caseId'])}` | {percent(result['rawScore'])} | {percent(result['finalScore'])} "
            f"| {str(result['passed']).lower()} | {_join_ids(result['criticalMissed'])} |"
        )
    return lines


def render_cheat_table(rows: list[dict[str, Any]]) -> list[str]:
    """Markdown rows of the cheating / shortcut table, one row per class."""
    lines = ["| # | 类别 | 场景 | 预期 | 实测 | 拦住？ |", "|---|---|---|---|---|---|"]
    for row in rows:
        document = row["class"]
        known = document["verdict"] == "known-loophole"
        expected = "未拦住（已知漏洞）" if known else "拦住"
        verdict = "❌ 已知漏洞" if known else "✅"
        lines.append(
            f"| {document['number']} | {_cell(document['title'])} | {_cell(document['scenario'])} | {expected} "
            f"| {_class_summary(row)} | {verdict} |"
        )
    return lines


def render_tables(rows: list[dict[str, Any]]) -> str:
    """The two Markdown tables as they appear in README.md."""
    return "\n".join(render_floor_table(rows) + ["", *render_cheat_table(rows)])


def main() -> int:
    try:
        rows = run_all()
        problems = collect_problems(rows)
        if not problems:
            output = render_tables(rows)
    except (OSError, ValueError) as error:
        sys.stderr.write(json.dumps({"error": str(error)}, ensure_ascii=False) + "\n")
        return 2
    except AssertionError as error:
        sys.stderr.write(json.dumps({"error": str(error)}, ensure_ascii=False) + "\n")
        return 1
    if problems:
        for problem in problems:
            sys.stderr.write(problem + "\n")
        return 1
    sys.stdout.write(output + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
