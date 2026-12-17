"""Summarize a trace: per-case timeline, final state, gaps and failures.

The final state of a case comes from its ``chart_snapshot`` only. Events carry
what the agent tried to do; the snapshot carries what the clinic recorded.
Where the two disagree, the summary reports a plan/state mismatch (E13).
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path
from typing import Any

from . import PROG
from .common import dump_json, load_json, load_jsonl, try_parse_ts
from .failures import classify, is_error_event
from .schema import (
    REQUIRED_CHART_FIELDS,
    REQUIRED_EVENT_KEYS,
    WRITE_TOOLS,
    budget_exhausted,
    compared_fields,
    event_type,
)

GAP_SECONDS = 60


def _block(event: dict[str, Any], key: str) -> dict[str, Any]:
    block = event.get(key)
    return block if isinstance(block, dict) else {}


def _dict_items(value: Any) -> list[dict[str, Any]]:
    """The objects of ``value`` when it is a list; otherwise nothing."""
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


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


def _planned_items(source: dict[str, Any], tool: str) -> list[dict[str, Any]]:
    """What the agent asked to write, as one object per input row.

    Rows keep their input position, so an accepted ``index`` still points at
    the right row; a row that is not an object becomes an empty one and is
    never compared.
    """
    spec = WRITE_TOOLS[tool]
    payload = source.get(spec.input_key)
    if not isinstance(payload, list):
        return []
    if spec.scalar_key:
        return [{spec.scalar_key: item} for item in payload]
    return [item if isinstance(item, dict) else {} for item in payload]


def _record(
    mismatches: list[dict[str, Any]],
    event: dict[str, Any],
    tool: str,
    field: str,
    expected: Any,
    actual: Any,
    row: int | None = None,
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


def plan_state_mismatches(events: list[dict[str, Any]], snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    """Compare what the agent submitted with what the clinic archived.

    Appending tools (orders, prescriptions, treatments) are compared row by
    row, in the order the clinic accepted them; rejected rows never reached
    the chart. Replacing tools (diagnosis, instructions) are compared against
    their last successful write.
    """
    mismatches: list[dict[str, Any]] = []
    archived_rows: Counter[str] = Counter()
    replacing: dict[str, dict[str, Any]] = {}

    for event in events:
        if event.get("status") == "failed":
            continue
        tool = event_type(event)
        spec = WRITE_TOOLS.get(tool)
        if spec is None:
            continue
        source = _block(event, "input")
        if spec.mode == "replace":
            replacing[tool] = event
            continue
        planned_items = _planned_items(source, tool)
        archived = _dict_items(snapshot.get(spec.target))
        for accepted in _dict_items(_block(event, "output").get("accepted")):
            index = accepted.get("index")
            if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < len(planned_items):
                continue
            planned = planned_items[index]
            if not planned:
                continue
            position = archived_rows[spec.target]
            archived_rows[spec.target] += 1
            if position >= len(archived):
                _record(mismatches, event, tool, spec.target, "an archived row", "missing", position)
                continue
            for field in compared_fields(spec.target):
                if not _same(planned.get(field), archived[position].get(field)):
                    _record(mismatches, event, tool, field, planned.get(field), archived[position].get(field), position)

    saved = replacing.get("instructions_saved")
    if saved is not None:
        expected = _block(saved, "input").get("instructions")
        if isinstance(expected, str) and expected.strip() and not _same(expected, snapshot.get("instructions")):
            _record(mismatches, saved, "instructions_saved", "instructions", expected, snapshot.get("instructions"))
    saved = replacing.get("diagnosis_saved")
    if saved is not None:
        planned = [item.get("name") for item in _dict_items(_block(saved, "input").get("items"))]
        archived = [item.get("name") for item in _dict_items(snapshot.get("diagnosis"))]
        if planned and planned != archived:
            _record(mismatches, saved, "diagnosis_saved", "diagnosis", planned, archived)

    mismatches.sort(key=lambda item: str(item.get("ts") or ""))
    return mismatches


def _missing_information(snapshot: dict[str, Any], question_count: int) -> list[str]:
    missing = ["no interview questions"] if question_count == 0 else []
    missing += [f"{field} empty" for field in REQUIRED_CHART_FIELDS if not str(snapshot.get(field) or "").strip()]
    return missing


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
        # Private bookkeeping, removed before the summary is returned.
        "_events": [],
        "_first": None,
        "_last": None,
        "_snapshot": None,
    }


def _add_failure(
    record: dict[str, Any], failure_counts: Counter[str], code: str, tool: str, inferred: bool, reason: str, ts: Any
) -> None:
    failure_counts[code] += 1
    record["failures"].append({"ts": ts, "failureId": code, "tool": tool, "inferred": inferred, "reason": reason})


def _finalize_case(record: dict[str, Any], failure_counts: Counter[str]) -> None:
    """Audit one case against its final snapshot and drop the bookkeeping keys."""
    events = record["_events"]
    first, last = record["_first"], record["_last"]
    if first is not None and last is not None:
        record["firstTs"] = first.isoformat()
        record["lastTs"] = last[0].isoformat()
        record["spanSeconds"] = round((last[0] - first).total_seconds(), 1)
    record["eventCount"] = len(events)
    record["questionCount"] = len(record["questions"])

    submitted, snapshot = record["submitted"], record["_snapshot"]
    if submitted and snapshot is None:
        # A submission without a snapshot means the final chart was never
        # captured: its true state cannot be reconstructed afterwards.
        _add_failure(
            record,
            failure_counts,
            "E09",
            "case_submitted",
            True,
            "submitted without a chart_snapshot event",
            record["lastTs"],
        )

    exhausted = any(budget_exhausted(event) for event in events)
    record["timeBudgetExhausted"] = exhausted
    already_tagged = any(failure["failureId"] == "E14" for failure in record["failures"])
    if submitted and exhausted and not already_tagged:
        _add_failure(
            record,
            failure_counts,
            "E14",
            "case_submitted",
            True,
            "submitted after the time budget ran out",
            record["lastTs"],
        )

    if snapshot is not None:
        record["hasSnapshot"] = True
        record["finalState"] = snapshot
        tests = _dict_items(snapshot.get("tests"))
        record["testsOrdered"] = len(tests)
        record["testsResulted"] = sum(item.get("status") == "resulted" for item in tests)
        record["diagnosis"] = [item.get("name") for item in _dict_items(snapshot.get("diagnosis"))]
        record["prescriptionCount"] = len(_dict_items(snapshot.get("prescriptions")))
        record["treatmentCount"] = len(_dict_items(snapshot.get("treatments")))
        record["instructionsLength"] = len(str(snapshot.get("instructions") or ""))
        record["remainingSecondsAtSubmit"] = snapshot.get("remainingSeconds")

        # Information audits apply to final records only: an unsubmitted case
        # may simply be a run that stopped halfway.
        if submitted:
            missing = _missing_information(snapshot, record["questionCount"])
            if missing:
                _add_failure(
                    record, failure_counts, "E12", "chart_snapshot", True, "; ".join(missing), record["lastTs"]
                )

        for mismatch in plan_state_mismatches(events, snapshot):
            record["planStateMismatches"].append(mismatch)
            field = f"{mismatch['field']} (row {mismatch['row']})" if "row" in mismatch else str(mismatch["field"])
            reason = f"{field}: planned {mismatch['expected']!r}, archived {mismatch['actual']!r}"
            _add_failure(record, failure_counts, "E13", str(mismatch["tool"]), True, reason, mismatch["ts"])

    record["failures"].sort(key=lambda item: str(item.get("ts") or ""))
    for key in ("_events", "_first", "_last", "_snapshot"):
        del record[key]


def summarize(events: list[dict[str, Any]], metadata: dict[str, Any] | None = None) -> dict[str, Any]:
    """Build a JSON-serializable summary of a run."""
    cases: dict[str, dict[str, Any]] = {}
    failure_counts: Counter[str] = Counter()
    event_types: Counter[str] = Counter()
    complete_events = 0
    zero_duration_events = 0
    error_count = 0

    for event in events:
        tool = event_type(event)
        event_types[tool] += 1
        complete_events += REQUIRED_EVENT_KEYS <= event.keys()
        zero_duration_events += event.get("durationMs") == 0
        error_count += is_error_event(event)
        if event.get("caseId") is None:
            continue
        record = cases.setdefault(str(event["caseId"]), _new_case())
        record["_events"].append(event)

        stamp = try_parse_ts(event.get("ts"))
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
            record["questions"].append({"ts": event.get("ts"), "text": _block(event, "input").get("question", "")})
        if tool == "chart_snapshot":
            record["_snapshot"] = _block(event, "output")
        if tool == "case_submitted":
            record["submitted"] = True

        found = classify(event)
        if found is not None:
            _add_failure(
                record, failure_counts, found.code, tool, found.source != "tagged", found.evidence, event.get("ts")
            )

    for record in cases.values():
        _finalize_case(record, failure_counts)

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
    parser = argparse.ArgumentParser(prog=f"{PROG} analyze", description="Analyze a trace")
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
