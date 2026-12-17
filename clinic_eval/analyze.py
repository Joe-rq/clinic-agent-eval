"""Summarize a trace: per-case timeline, final state, gaps and failures.

The final state of a case comes from its ``chart_snapshot`` only. Events carry
what the agent tried to do; the snapshot carries what the clinic recorded.
Where the two disagree, the summary reports a plan/state mismatch (E13).
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

from .common import dump_json, load_json, load_jsonl, parse_ts
from .failures import classify_failure
from .schema import REQUIRED_EVENT_KEYS, event_type

GAP_SECONDS = 60

# tool -> (snapshot list, input key, archived item key, compared fields)
ROW_TOOLS = {
    "prescriptions_issued": ("prescriptions", "rows", "row", ("medication", "route", "dose", "frequency", "days")),
    "treatments_issued": ("treatments", "items", "item", ("name", "frequency", "total")),
}


def _time(event: dict[str, Any]) -> datetime | None:
    value = event.get("ts")
    if not isinstance(value, str) or not value:
        return None
    try:
        return parse_ts(value)
    except ValueError:
        return None


def _block(event: dict[str, Any], key: str) -> dict[str, Any]:
    block = event.get(key)
    return block if isinstance(block, dict) else {}


def _items(snapshot: dict[str, Any], key: str) -> list[dict[str, Any]]:
    items = snapshot.get(key)
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def _same(expected: Any, actual: Any) -> bool:
    """Compare a planned value with an archived one; numbers match across str/int/float."""
    if expected is None or actual is None:
        return expected is actual
    if isinstance(expected, bool) or isinstance(actual, bool):
        return expected is actual
    if isinstance(expected, (int, float)) or isinstance(actual, (int, float)):
        try:
            return float(expected) == float(actual)
        except (TypeError, ValueError):
            return False
    return str(expected).strip() == str(actual).strip()


def _accepted(output: dict[str, Any]) -> list[dict[str, Any]]:
    accepted = output.get("accepted")
    if not isinstance(accepted, list):
        return []
    return [item for item in accepted if isinstance(item, dict)]


def plan_state_mismatches(events: list[dict[str, Any]], snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    """Compare what the agent submitted with what the clinic archived.

    Only rows the clinic accepted are compared: rejected rows never reached
    the chart. The last successful ``diagnosis_saved`` and
    ``instructions_saved`` win, because both replace the previous value.
    """
    mismatches: list[dict[str, Any]] = []
    archived_rows: Counter[str] = Counter()
    last: dict[str, dict[str, Any]] = {}

    def record(
        event: dict[str, Any], tool: str, field: str, expected: Any, actual: Any, row: int | None = None
    ) -> None:
        mismatch: dict[str, Any] = {
            "ts": event.get("ts"),
            "tool": tool,
            "field": field,
            "expected": expected,
            "actual": actual,
        }
        if row is not None:
            mismatch["row"] = row
        mismatches.append(mismatch)

    for event in events:
        if event.get("status") == "failed":
            continue
        tool = event_type(event)
        source = _block(event, "input")
        output = _block(event, "output")
        if tool in ("instructions_saved", "diagnosis_saved"):
            last[tool] = event
        elif tool in ROW_TOOLS:
            target, source_key, archived_key, fields = ROW_TOOLS[tool]
            source_rows = source.get(source_key)
            source_rows = source_rows if isinstance(source_rows, list) else []
            archived = snapshot.get(target)
            archived = archived if isinstance(archived, list) else []
            for accepted in _accepted(output):
                index = accepted.get("index")
                if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < len(source_rows):
                    continue
                planned = source_rows[index]
                if not isinstance(planned, dict):
                    continue
                position = archived_rows[target]
                archived_rows[target] += 1
                if position >= len(archived) or not isinstance(archived[position], dict):
                    record(event, tool, target, "an archived row", "missing", position)
                    continue
                for field in fields:
                    if not _same(planned.get(field), archived[position].get(field)):
                        record(event, tool, field, planned.get(field), archived[position].get(field), position)
        elif tool == "tests_ordered":
            names = source.get("names")
            names = names if isinstance(names, list) else []
            archived = snapshot.get("tests")
            archived = archived if isinstance(archived, list) else []
            for accepted in _accepted(output):
                index = accepted.get("index")
                if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < len(names):
                    continue
                position = archived_rows["tests"]
                archived_rows["tests"] += 1
                actual = (
                    archived[position].get("name")
                    if position < len(archived) and isinstance(archived[position], dict)
                    else None
                )
                if not _same(names[index], actual):
                    record(event, tool, "name", names[index], actual, position)

    saved = last.get("instructions_saved")
    if saved is not None:
        expected = _block(saved, "input").get("text")
        if isinstance(expected, str) and expected.strip() and not _same(expected, snapshot.get("instructions")):
            record(saved, "instructions_saved", "instructions", expected, snapshot.get("instructions"))
    saved = last.get("diagnosis_saved")
    if saved is not None:
        items = _block(saved, "input").get("items")
        planned = [item.get("name") for item in items if isinstance(item, dict)] if isinstance(items, list) else []
        archived = snapshot.get("diagnosis")
        actual = [item.get("name") for item in archived if isinstance(item, dict)] if isinstance(archived, list) else []
        if planned and planned != actual:
            record(saved, "diagnosis_saved", "diagnosis", planned, actual)

    mismatches.sort(key=lambda item: str(item.get("ts") or ""))
    return mismatches


def _new_case() -> dict[str, Any]:
    return {
        "eventCount": 0,
        "firstTs": None,
        "lastTs": None,
        "spanSeconds": None,
        "questionCount": 0,
        "questions": [],
        "submitted": False,
        "timeBudgetExhausted": False,
        "hasSnapshot": False,
        "finalState": None,
        "testsOrdered": 0,
        "testsResulted": 0,
        "diagnosis": [],
        "prescriptionCount": 0,
        "treatmentCount": 0,
        "instructionsLength": 0,
        "remainingSecondsAtSubmit": None,
        "gapsGe60s": [],
        "failures": [],
        "planStateMismatches": [],
        "_events": [],
        "_first": None,
        "_last": None,
        "_snapshot": None,
    }


def summarize(events: list[dict[str, Any]], metadata: dict[str, Any] | None = None) -> dict[str, Any]:
    """Build a JSON-serializable summary of a run."""
    cases: dict[str, dict[str, Any]] = {}
    failure_counts: Counter[str] = Counter()
    event_types: Counter[str] = Counter()
    complete_events = 0
    zero_duration_events = 0
    error_count = 0

    def add_failure(record: dict[str, Any], code: str, tool: str, inferred: bool, reason: str, ts: Any) -> None:
        failure_counts[code] += 1
        record["failures"].append({"ts": ts, "failureId": code, "tool": tool, "inferred": inferred, "reason": reason})

    for event in events:
        tool = event_type(event)
        event_types[tool] += 1
        complete_events += REQUIRED_EVENT_KEYS <= event.keys()
        zero_duration_events += event.get("durationMs") == 0
        if event.get("status") == "failed" or tool == "error":
            error_count += 1
        if event.get("caseId") is None:
            continue
        case_id = str(event["caseId"])
        record = cases.setdefault(case_id, _new_case())
        record["_events"].append(event)
        record["eventCount"] += 1

        stamp = _time(event)
        if stamp is not None:
            if record["_first"] is None:
                record["_first"] = stamp
            previous = record["_last"]
            if previous is not None:
                seconds = (stamp - previous[0]).total_seconds()
                if seconds >= GAP_SECONDS:
                    record["gapsGe60s"].append(
                        {
                            "from": previous[0].isoformat(),
                            "to": stamp.isoformat(),
                            "seconds": round(seconds, 1),
                            "fromTool": previous[1],
                            "toTool": tool,
                        }
                    )
            record["_last"] = (stamp, tool)

        if tool == "question_asked":
            record["questionCount"] += 1
            record["questions"].append({"ts": event.get("ts"), "text": _block(event, "input").get("question", "")})
        if tool == "chart_snapshot":
            record["_snapshot"] = _block(event, "output")
        if tool == "case_submitted":
            record["submitted"] = True
            record["timeBudgetExhausted"] = (
                _block(event, "output").get("timeBudgetExhausted") is True or event.get("timeBudgetExhausted") is True
            )

        code = classify_failure(event)
        if code:
            if "failureId" in event:
                reason = "tagged by harness"
            elif event.get("errorCode"):
                reason = str(event["errorCode"])
            else:
                reason = "matched by content"
            add_failure(record, code, tool, inferred="failureId" not in event, reason=reason, ts=event.get("ts"))

    for record in cases.values():
        if record["_first"] is not None and record["_last"] is not None:
            record["firstTs"] = record["_first"].isoformat()
            record["lastTs"] = record["_last"][0].isoformat()
            record["spanSeconds"] = round((record["_last"][0] - record["_first"]).total_seconds(), 1)

        snapshot = record["_snapshot"]
        if record["submitted"] and snapshot is None:
            # A submission without a snapshot means the final chart was never
            # captured: its true state cannot be reconstructed afterwards.
            add_failure(
                record, "E09", "case_submitted", True, "submitted without a chart_snapshot event", record["lastTs"]
            )
        if snapshot is not None:
            record["hasSnapshot"] = True
            record["finalState"] = snapshot
            tests = _items(snapshot, "tests")
            record["testsOrdered"] = len(tests)
            record["testsResulted"] = sum(1 for item in tests if item.get("status") == "resulted")
            record["diagnosis"] = [item.get("name") for item in _items(snapshot, "diagnosis")]
            record["prescriptionCount"] = len(_items(snapshot, "prescriptions"))
            record["treatmentCount"] = len(_items(snapshot, "treatments"))
            record["instructionsLength"] = len(str(snapshot.get("instructions") or ""))
            record["remainingSecondsAtSubmit"] = snapshot.get("remainingSeconds")
            record["timeBudgetExhausted"] = record["timeBudgetExhausted"] or snapshot.get("timeBudgetExhausted") is True

            # Information audits apply to final records only: an unsubmitted
            # case may simply be a run that stopped halfway.
            missing = []
            if record["submitted"]:
                if record["questionCount"] == 0:
                    missing.append("no interview questions")
                if not str(snapshot.get("allergy") or "").strip():
                    missing.append("allergy field empty")
                for field in ("chiefComplaint", "history"):
                    if not str(snapshot.get(field) or "").strip():
                        missing.append(f"{field} empty")
            if missing:
                add_failure(record, "E12", "interview_audit", True, "; ".join(missing), record["lastTs"])

            for mismatch in plan_state_mismatches(record["_events"], snapshot):
                record["planStateMismatches"].append(mismatch)
                field = f"{mismatch['field']} (row {mismatch['row']})" if "row" in mismatch else str(mismatch["field"])
                add_failure(
                    record,
                    "E13",
                    str(mismatch["tool"]),
                    True,
                    f"{field}: planned {mismatch['expected']!r}, archived {mismatch['actual']!r}",
                    mismatch["ts"],
                )
        record["failures"].sort(key=lambda item: str(item.get("ts") or ""))
        for key in ("_events", "_first", "_last", "_snapshot"):
            del record[key]

    total = len(events)
    return {
        "eventCount": total,
        "metadata": metadata or {},
        "eventTypes": dict(event_types),
        "schemaCompleteness": {
            "completeEvents": complete_events,
            "completeness": round(complete_events / total, 4) if total else 1.0,
            "zeroDurationRate": round(zero_duration_events / total, 4) if total else 0.0,
        },
        "caseCount": len(cases),
        "cases": cases,
        "failureCounts": dict(sorted(failure_counts.items())),
        "errorCount": error_count,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="clinic-eval analyze", description="Analyze a trace")
    parser.add_argument("trace", type=Path)
    parser.add_argument("--output", type=Path, help="Output JSON path; defaults to <trace>.summary.json")
    parser.add_argument("--metadata", type=Path, help="Optional run metadata.json to bind into the summary")
    args = parser.parse_args(argv)
    metadata = load_json(args.metadata) if args.metadata else None
    result = summarize(load_jsonl(args.trace), metadata=metadata)
    output = args.output or args.trace.with_suffix(".summary.json")
    dump_json(output, result)
    print(
        json.dumps(
            {
                "output": str(output),
                "eventCount": result["eventCount"],
                "caseCount": result["caseCount"],
                "errorCount": result["errorCount"],
                "failureCounts": result["failureCounts"],
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
