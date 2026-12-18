"""Summarize a trace: per-case timeline, final state, gaps and failures.

The final state of a case comes from its ``chart_snapshot`` only. Events carry
what the agent tried to do; the snapshot carries what the clinic recorded.
Where the two disagree, the summary reports a plan/state mismatch (E13).
"""

from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path
from typing import Any

from . import PROG
from .common import dump_json, emit_json, ensure_distinct_output, in_time_order, load_json, load_jsonl, try_parse_ts
from .failures import classify, is_error_event
from .schema import (
    LIST_ITEM_KEYS,
    REQUIRED_CHART_FIELDS,
    REQUIRED_EVENT_KEYS,
    RESULTED,
    WRITE_TOOLS,
    budget_exhausted,
    case_id,
    compared_fields,
    event_type,
    is_submission,
    snapshot_of,
)

GAP_SECONDS = 60
MAX_TEXT = 200


def _clip(value: Any) -> Any:
    """Shorten a long string so one huge field cannot bloat the summary."""
    if isinstance(value, str) and len(value) > MAX_TEXT:
        return value[:MAX_TEXT] + "…"
    if isinstance(value, list):
        return [_clip(item) for item in value]
    return value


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
        except (TypeError, ValueError, OverflowError):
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
        "expected": _clip(expected),
        "actual": _clip(actual),
    }
    if row is not None:
        mismatch["row"] = row
    mismatches.append(mismatch)


def plan_state_mismatches(events: list[dict[str, Any]], snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    """Compare what the agent submitted with what the clinic archived.

    Appending tools (orders, prescriptions, treatments) are compared row by
    row, in the order the clinic accepted them; rejected rows never reached
    the chart. Only the fields the agent actually supplied are compared.
    Replacing tools (diagnosis, instructions) are compared against their last
    successful write.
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
                _record(mismatches, event, tool, f"{spec.target}[{position}]", "archived", "absent")
                continue
            for field in compared_fields(spec.target):
                if field in planned and not _same(planned[field], archived[position].get(field)):
                    _record(mismatches, event, tool, field, planned[field], archived[position].get(field), position)

    for tool, event in replacing.items():
        spec = WRITE_TOOLS[tool]
        planned = _block(event, "input").get(spec.input_key)
        archived = snapshot.get(spec.target)
        if spec.target in LIST_ITEM_KEYS:
            key = compared_fields(spec.target)[0]
            planned = [item.get(key) for item in _dict_items(planned)]
            archived = [item.get(key) for item in _dict_items(archived)]
            if planned and planned != archived:
                _record(mismatches, event, tool, spec.target, planned, archived)
        elif isinstance(planned, str) and planned.strip() and not _same(planned, archived):
            _record(mismatches, event, tool, spec.target, planned, archived)

    return in_time_order(mismatches)


def _missing_information(snapshot: dict[str, Any], question_count: int) -> list[str]:
    missing = ["no interview questions"] if question_count == 0 else []
    missing += [f"{field} empty" for field in REQUIRED_CHART_FIELDS if not str(snapshot.get(field) or "").strip()]
    return missing


def _add_failure(
    record: dict[str, Any], failure_counts: Counter[str], code: str, tool: str, source: str, reason: str, ts: Any
) -> None:
    failure_counts[code] += 1
    record["failures"].append({"ts": ts, "failureId": code, "tool": tool, "source": source, "reason": _clip(reason)})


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
        "_event_codes": set(),
        "_first": None,
        "_last": None,
        "_snapshot": None,
    }


def _finalize_case(record: dict[str, Any], failure_counts: Counter[str]) -> None:
    """Audit one case against its final snapshot and drop the bookkeeping keys."""
    events: list[dict[str, Any]] = record.pop("_events")
    reported: set[str] = record.pop("_event_codes")
    first, last = record.pop("_first"), record.pop("_last")
    if first is not None and last is not None:
        record["firstTs"] = first.isoformat()
        record["lastTs"] = last[0].isoformat()
        record["spanSeconds"] = round((last[0] - first).total_seconds(), 1)
    record["eventCount"] = len(events)
    record["questionCount"] = len(record["questions"])
    submitted, snapshot = record["submitted"], record.pop("_snapshot")

    def audit(code: str, tool: str, reason: str, ts: Any = None) -> None:
        # An audit code is recorded at most once per case, and never when an
        # event of the case already reported it.
        if code in reported:
            return
        reported.add(code)
        _add_failure(record, failure_counts, code, tool, "audit", reason, record["lastTs"] if ts is None else ts)

    if submitted and snapshot is None:
        # A submission without a snapshot means the final chart was never
        # captured: its true state cannot be reconstructed afterwards.
        audit("E09", "case_submitted", "submitted without a chart_snapshot event")

    exhausted = any(budget_exhausted(event) for event in events)
    record["timeBudgetExhausted"] = exhausted
    if submitted and exhausted:
        audit("E14", "case_submitted", "submitted after the time budget ran out")

    if snapshot is not None:
        record["hasSnapshot"] = True
        record["finalState"] = snapshot
        tests = _dict_items(snapshot.get("tests"))
        record["testsOrdered"] = len(tests)
        record["testsResulted"] = sum(item.get("status") == RESULTED for item in tests)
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
                audit("E12", "chart_snapshot", "; ".join(missing))

        # Every mismatch is listed; together they count as one E13 for the case.
        mismatches = plan_state_mismatches(events, snapshot)
        record["planStateMismatches"] = mismatches
        if mismatches:
            first = mismatches[0]
            reason = f"{_where(first)}: planned {first['expected']!r}, archived {first['actual']!r}"
            if len(mismatches) > 1:
                reason = f"{len(mismatches)} mismatches; first: {reason}"
            audit("E13", str(first["tool"]), reason, first["ts"])

    record["failures"] = in_time_order(record["failures"])


def _where(mismatch: dict[str, Any]) -> str:
    """``field`` or ``field (row n)``: where in the chart a mismatch sits."""
    field = str(mismatch["field"])
    return f"{field} (row {mismatch['row']})" if "row" in mismatch else field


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
        case = case_id(event)
        if case is None:
            continue
        record = cases.get(case)
        if record is None:
            record = cases[case] = _new_case()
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
            question = _block(event, "input").get("question", "")
            record["questions"].append(
                {"ts": event.get("ts"), "question": _clip(question) if isinstance(question, str) else question}
            )
        if record["_snapshot"] is None:
            record["_snapshot"] = snapshot_of(event)
        if is_submission(event):
            record["submitted"] = True

        found = classify(event)
        if found is not None:
            record["_event_codes"].add(found.code)
            _add_failure(record, failure_counts, found.code, tool, found.source, found.evidence, event.get("ts"))

    for record in cases.values():
        _finalize_case(record, failure_counts)

    total = len(events)
    return {
        "eventCount": total,
        "metadata": metadata if isinstance(metadata, dict) else {},
        "eventTypes": dict(event_types),
        "schemaCompleteness": {
            "completeEvents": complete_events,
            "completeness": round(complete_events / total, 4) if total else None,
            "zeroDurationRate": round(zero_duration_events / total, 4) if total else None,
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
    output = args.output or args.trace.with_suffix(".summary.json")
    ensure_distinct_output(output, args.trace)
    metadata = load_json(args.metadata) if args.metadata else None
    result = summarize(load_jsonl(args.trace), metadata=metadata)
    dump_json(output, result)
    emit_json(
        {
            "output": str(output),
            "eventCount": result["eventCount"],
            "caseCount": result["caseCount"],
            "errorCount": result["errorCount"],
            "failureCounts": result["failureCounts"],
        }
    )
    return 0
