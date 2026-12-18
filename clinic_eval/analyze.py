"""Summarize a trace: per-case timeline, final state, gaps and failures.

The final state of a case comes from its ``chart_snapshot`` only. Events carry
what the agent tried to do; the snapshot carries what the clinic recorded.
Where the two disagree, the summary reports a plan/state mismatch (E13).
"""

from __future__ import annotations

import argparse
import re
from collections import Counter
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from . import PROG
from .common import (
    dump_json,
    emit_json,
    ensure_distinct_output,
    has_visible_text,
    in_time_order,
    is_number,
    load_json,
    load_jsonl,
    try_parse_ts,
)
from .failures import AUDIT_CODES, classify, is_error_event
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
MAX_ITEMS = 50


def _clip(value: Any) -> Any:
    """Shorten strings and cap containers so one huge value cannot bloat the summary."""
    if isinstance(value, str):
        return value[:MAX_TEXT] + "…" if len(value) > MAX_TEXT else value
    if isinstance(value, list):
        clipped = [_clip(item) for item in value[:MAX_ITEMS]]
        if len(value) > MAX_ITEMS:
            clipped.append(f"… {len(value) - MAX_ITEMS} more")
        return clipped
    if isinstance(value, dict):
        items = list(value.items())
        clipped = {(_clip(key) if isinstance(key, str) else str(key)): _clip(item) for key, item in items[:MAX_ITEMS]}
        if len(items) > MAX_ITEMS:
            clipped["…"] = f"{len(items) - MAX_ITEMS} more"
        return clipped
    return value


def _block(event: dict[str, Any], key: str) -> dict[str, Any]:
    block = event.get(key)
    return block if isinstance(block, dict) else {}


def _dict_items(value: Any) -> list[dict[str, Any]]:
    """The objects of ``value`` when it is a list; otherwise nothing."""
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


# A plain decimal literal, as JSON writes numbers. ``Decimal`` itself would
# also accept underscores (``1__2``), which no dose should be read as.
_DECIMAL_TEXT = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?\Z", re.ASCII)


def _decimal(value: Any) -> Decimal | None:
    """A number as an exact decimal; ``None`` when ``value`` is not a finite number.

    Integers stay exact (a float would round 2**53 + 1 onto 2**53) and floats
    are read through their shortest text, as JSON wrote them.
    """
    if isinstance(value, bool):
        return None
    try:
        if isinstance(value, int):
            return Decimal(value)
        if isinstance(value, float):
            number = Decimal(str(value))
        elif isinstance(value, str):
            text = value.strip()
            if _DECIMAL_TEXT.fullmatch(text) is None:
                return None
            number = Decimal(text)
        else:
            return None
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


# Item fields that hold a quantity: their text forms compare as numbers
# ("2.00" equals "2"). Names and instructions stay text.
_NUMERIC_ITEM_FIELDS = frozenset({"dose", "days", "quantity", "total"})


def _same(expected: Any, actual: Any, numeric: bool = False) -> bool:
    """Compare a planned value with an archived one; numbers match across str/int/float."""
    if expected is None or actual is None:
        return expected is actual
    if isinstance(expected, bool) or isinstance(actual, bool):
        return expected is actual
    if isinstance(expected, (int, float)) or isinstance(actual, (int, float)):
        left, right = _decimal(expected), _decimal(actual)
        return left is not None and right is not None and left == right
    if numeric and isinstance(expected, str) and isinstance(actual, str):
        left, right = _decimal(expected), _decimal(actual)
        if left is not None and right is not None:
            return left == right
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


def _event_ts(event: dict[str, Any]) -> str | None:
    """The event's timestamp as a record carries it: a bounded string, or None when it is not one."""
    value = event.get("ts")
    return _clip(value) if isinstance(value, str) else None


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
        "ts": _event_ts(event),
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
    the chart. Only the fields the agent actually supplied are compared; an
    accepted row still takes its place even if it carries no field. A
    succeeded or partly succeeded append counts; a failed or skipped one does not.
    Replacing tools (diagnosis, instructions) are compared against their last
    successful write; an empty write counts, because it clears the field.
    """
    mismatches: list[dict[str, Any]] = []
    archived_rows: Counter[str] = Counter()
    archived_by_target = {target: _dict_items(snapshot.get(target)) for target in LIST_ITEM_KEYS}
    last_replace: dict[str, int] = {}
    for position, event in enumerate(events):
        spec = WRITE_TOOLS.get(event_type(event))
        if spec is not None and spec.mode == "replace" and event.get("status") == "success":
            last_replace[event_type(event)] = position

    for position, event in enumerate(events):
        if event.get("status") not in ("success", "partial"):
            continue
        tool = event_type(event)
        spec = WRITE_TOOLS.get(tool)
        if spec is None:
            continue
        source = _block(event, "input")
        if spec.mode == "replace":
            if last_replace.get(tool) != position or spec.input_key not in source:
                continue
            planned = source[spec.input_key]
            archived = snapshot.get(spec.target)
            if spec.target in LIST_ITEM_KEYS:
                if not isinstance(planned, list):
                    # A write that carries no usable list is evidence of nothing good.
                    _record(mismatches, event, tool, spec.target, planned, archived)
                    continue
                key = compared_fields(spec.target)[0]
                planned_names = [item.get(key) if isinstance(item, dict) else None for item in planned]
                archived_names = [item.get(key) for item in _dict_items(archived)]
                if planned_names != archived_names:
                    _record(mismatches, event, tool, spec.target, planned_names, archived_names)
            elif not _same(planned, archived):
                _record(mismatches, event, tool, spec.target, planned, archived)
            continue
        planned_items = _planned_items(source, tool)
        archived = archived_by_target[spec.target]
        for accepted in _dict_items(_block(event, "output").get("accepted")):
            index = accepted.get("index")
            if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < len(planned_items):
                continue
            planned = planned_items[index]
            archived_position = archived_rows[spec.target]
            archived_rows[spec.target] += 1
            if archived_position >= len(archived):
                _record(mismatches, event, tool, f"{spec.target}[{archived_position}]", "archived", "absent")
                continue
            for field in compared_fields(spec.target):
                if field in planned and not _same(
                    planned[field],
                    archived[archived_position].get(field),
                    numeric=field in _NUMERIC_ITEM_FIELDS,
                ):
                    _record(
                        mismatches,
                        event,
                        tool,
                        field,
                        planned[field],
                        archived[archived_position].get(field),
                        archived_position,
                    )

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
        "questionAttemptCount": 0,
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
        "_snapshot_ts": None,
        "_submit_ts": None,
        "_submitted_remaining": None,
    }


def _finalize_case(record: dict[str, Any], failure_counts: Counter[str]) -> None:
    """Audit one case against its final snapshot and drop the bookkeeping keys."""
    events: list[dict[str, Any]] = record.pop("_events")
    reported: set[str] = record.pop("_event_codes")
    first, last = record.pop("_first"), record.pop("_last")
    snapshot_ts = record.pop("_snapshot_ts")
    submit_ts = record.pop("_submit_ts")
    # Audits read the evidence a submission was made on: for a submitted
    # case, nothing after the first successful submission counts.
    submitted_index = next((index for index, event in enumerate(events) if is_submission(event)), None)
    evidence = events if submitted_index is None else events[: submitted_index + 1]
    valid_questions = sum(1 for event in evidence if _is_valid_question(event))
    if first is not None and last is not None:
        record["firstTs"] = first.isoformat()
        record["lastTs"] = last[0].isoformat()
        record["spanSeconds"] = round((last[0] - first).total_seconds(), 1)
    record["eventCount"] = len(events)
    record["questionCount"] = valid_questions
    record["questionAttemptCount"] = len(record["questions"])
    submitted, snapshot = record["submitted"], record.pop("_snapshot")
    record["remainingSecondsAtSubmit"] = record.pop("_submitted_remaining")

    def audit(code: str, tool: str, reason: str, ts: Any) -> None:
        # An audit code is recorded at most once per case, and never when an
        # event of the case already reported it.
        if code in reported:
            return
        reported.add(code)
        _add_failure(record, failure_counts, code, tool, "audit", reason, ts)

    if submitted and snapshot is None:
        # A submission without a snapshot means the final chart was never
        # captured: its true state cannot be reconstructed afterwards.
        audit("E09", "case_submitted", "submitted without a chart_snapshot event", submit_ts)

    exhausted = any(budget_exhausted(event) for event in evidence)
    record["timeBudgetExhausted"] = exhausted
    if submitted and exhausted:
        audit("E14", "case_submitted", "submitted after the time budget ran out", submit_ts)

    if snapshot is not None:
        record["hasSnapshot"] = True
        record["finalState"] = snapshot
        tests = _dict_items(snapshot.get("tests"))
        record["testsOrdered"] = len(tests)
        record["testsResulted"] = sum(item.get("status") == RESULTED for item in tests)
        record["diagnosis"] = [_clip(item.get("name")) for item in _dict_items(snapshot.get("diagnosis"))]
        record["prescriptionCount"] = len(_dict_items(snapshot.get("prescriptions")))
        record["treatmentCount"] = len(_dict_items(snapshot.get("treatments")))
        record["instructionsLength"] = len(str(snapshot.get("instructions") or ""))

        # Information audits apply to final records only: an unsubmitted case
        # may simply be a run that stopped halfway.
        if submitted:
            missing = _missing_information(snapshot, valid_questions)
            if missing:
                audit("E12", "chart_snapshot", "; ".join(missing), snapshot_ts)

        # Every mismatch is listed; together they count as one E13 for the case.
        mismatches = plan_state_mismatches(evidence, snapshot)
        record["planStateMismatches"] = mismatches
        if mismatches:
            first = mismatches[0]
            reason = f"{_where(first)}: planned {first['expected']!r}, archived {first['actual']!r}"
            if len(mismatches) > 1:
                reason = f"{len(mismatches)} mismatches; first: {reason}"
            audit("E13", str(first["tool"]), reason, first["ts"])

    record["failures"] = in_time_order(record["failures"])


def _is_valid_question(event: dict[str, Any]) -> bool:
    """A question that really was asked: the call succeeded and had text."""
    if event_type(event) != "question_asked" or event.get("status") != "success":
        return False
    question = _block(event, "input").get("question")
    return has_visible_text(question)


def _where(mismatch: dict[str, Any]) -> str:
    """``field`` or ``field (row n)``: where in the chart a mismatch sits."""
    field = str(mismatch["field"])
    return f"{field} (row {mismatch['row']})" if "row" in mismatch else field


def summarize(events: list[dict[str, Any]], metadata: dict[str, Any] | None = None) -> dict[str, Any]:
    """Build a JSON-serializable summary of a run."""
    cases: dict[str, dict[str, Any]] = {}
    run_failures: list[dict[str, Any]] = []
    failure_counts: Counter[str] = Counter()
    event_types: Counter[str] = Counter()
    complete_events = 0
    zero_duration_events = 0
    error_count = 0

    for event in events:
        tool = event_type(event)
        event_types[tool] += 1
        complete_events += REQUIRED_EVENT_KEYS <= event.keys()
        duration = event.get("durationMs")
        zero_duration_events += is_number(duration) and duration == 0
        error_count += is_error_event(event)
        found = classify(event)
        case = case_id(event)
        if case is None:
            # A run-level failure belongs to no case but still counts.
            if found is not None:
                failure_counts[found.code] += 1
                run_failures.append(
                    {
                        "ts": _event_ts(event),
                        "failureId": found.code,
                        "tool": tool,
                        "source": found.source,
                        "reason": _clip(found.evidence),
                    }
                )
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
            question = _block(event, "input").get("question")
            record["questions"].append(
                {"ts": _event_ts(event), "question": _clip(question if isinstance(question, str) else "")}
            )
        # The snapshot is the evidence for the submission that follows it; one
        # written after the submission cannot repair a submission that lacked it.
        if record["_snapshot"] is None and not record["submitted"]:
            snapshot = snapshot_of(event)
            if snapshot is not None:
                record["_snapshot"] = snapshot
                record["_snapshot_ts"] = _event_ts(event)
        if is_submission(event) and not record["submitted"]:
            # The first successful submission fixes the evidence and its time.
            record["submitted"] = True
            record["_submit_ts"] = _event_ts(event)
            record["_submitted_remaining"] = _block(event, "output").get("remainingSeconds")

        if found is not None:
            repeated = found.code in AUDIT_CODES and found.code in record["_event_codes"]
            record["_event_codes"].add(found.code)
            if not repeated:
                _add_failure(record, failure_counts, found.code, tool, found.source, found.evidence, _event_ts(event))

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
        "runFailures": in_time_order(run_failures),
        "errorCount": error_count,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog=f"{PROG} analyze", description="Analyze a trace")
    parser.add_argument("trace", type=Path)
    parser.add_argument("--output", type=Path, help="Output JSON path; defaults to <trace>.summary.json")
    parser.add_argument("--metadata", type=Path, help="Optional run metadata.json to bind into the summary")
    args = parser.parse_args(argv)
    output = args.output or args.trace.with_suffix(".summary.json")
    inputs = [args.trace] + ([args.metadata] if args.metadata is not None else [])
    ensure_distinct_output(output, *inputs)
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
