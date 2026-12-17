"""Validate a trace against schema v1.

Three groups of checks run over every event: envelope integrity (required
fields, status, timestamps, unique action ids), privacy (no contact details,
tokens, identity fields, personal paths or raw page dumps) and case structure
(a case may only be submitted after its ``chart_snapshot`` was written).
"""

from __future__ import annotations

import argparse
import json
import re
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

from .common import load_jsonl, parse_ts
from .schema import (
    CASE_TOOLS,
    KNOWN_TOOLS,
    REQUIRED_EVENT_KEYS,
    RUN_TOOLS,
    VALID_STATUS,
    event_type,
    validate_chart,
)

EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
PHONE = re.compile(r"(?<!\d)(?:\+?86[- ]?)?1[3-9]\d{9}(?!\d)")
TOKEN = re.compile(r"(?:sk-[A-Za-z0-9]{16,}|Bearer\s+[A-Za-z0-9._-]+|Cookie\s*:\s*[^\n]+)", re.IGNORECASE)
FULL_PAGE_MARKERS = ("<!doctype html", "<html", "innertext")
IDENTITY_KEYS = {"demographic", "patientName", "realName", "accountId"}
OBSERVATION_BLOCKS = ("observation", "before", "after", "input", "output")


def has_absolute_personal_path(value: str) -> bool:
    if re.search(r"(?<![A-Za-z])[A-Za-z]:[\\/]", value):
        return True
    if "\\\\\\\\" in value:
        return True
    return bool(re.search(r"(?<!:)\/(?:Users|home|tmp|var|etc|opt|srv|mnt|media)\/", value))


def contains_identity_field(value: Any) -> bool:
    if isinstance(value, dict):
        for key, item in value.items():
            if key in IDENTITY_KEYS and item not in (None, "", []):
                return True
            if contains_identity_field(item):
                return True
    elif isinstance(value, list):
        return any(contains_identity_field(item) for item in value)
    return False


def valid_ts(value: Any) -> bool:
    if not isinstance(value, str) or not value:
        return False
    try:
        parse_ts(value)
    except ValueError:
        return False
    return True


def validate(events: list[dict[str, Any]]) -> tuple[list[str], list[str]]:
    """Return ``(errors, warnings)``. An empty error list means the trace is valid."""
    errors: list[str] = []
    warnings: list[str] = []
    seen_action_ids: set[str] = set()
    run_ids: set[str] = set()
    last_ts: datetime | None = None
    snapshots: dict[str, list[int]] = defaultdict(list)
    submitted: dict[str, list[int]] = defaultdict(list)
    case_tools: dict[str, list[tuple[int, str]]] = defaultdict(list)

    for index, event in enumerate(events, start=1):
        prefix = f"event {index}"
        missing = sorted(REQUIRED_EVENT_KEYS - event.keys())
        if missing:
            errors.append(f"{prefix}: missing fields {missing}")

        duration = event.get("durationMs")
        if isinstance(duration, bool) or not isinstance(duration, (int, float)) or duration < 0:
            errors.append(f"{prefix}: durationMs must be a nonnegative number")

        action_id = event.get("actionId")
        if isinstance(action_id, str):
            if action_id in seen_action_ids:
                errors.append(f"{prefix}: duplicate actionId {action_id}")
            seen_action_ids.add(action_id)

        run_id = event.get("runId")
        if isinstance(run_id, str):
            run_ids.add(run_id)
            if valid_ts(event.get("ts")):
                parsed = parse_ts(event["ts"])
                if parsed.tzinfo is None:
                    errors.append(f"{prefix}: timestamp must include timezone")
                elif last_ts is not None and parsed < last_ts:
                    errors.append(f"{prefix}: timestamp is earlier than the previous event")
                else:
                    last_ts = parsed
        if not valid_ts(event.get("ts")):
            errors.append(f"{prefix}: invalid or missing ts")

        if event.get("status") not in VALID_STATUS:
            errors.append(f"{prefix}: invalid status {event.get('status')!r}")
        if event.get("status") == "failed" and not event.get("errorCode"):
            warnings.append(f"{prefix}: failed event missing errorCode")

        tool = event_type(event)
        if tool not in KNOWN_TOOLS:
            warnings.append(f"{prefix}: unknown tool {tool!r}")
        case = event.get("caseId")
        if tool in RUN_TOOLS and case is not None:
            errors.append(f"{prefix}: run-level tool {tool!r} must have caseId null")
        if tool in CASE_TOOLS and tool not in ("error", "handoff") and case is None:
            errors.append(f"{prefix}: case tool {tool!r} requires caseId")

        raw = json.dumps(event, ensure_ascii=False)
        if EMAIL.search(raw):
            errors.append(f"{prefix}: email detected; run the redact command")
        if PHONE.search(raw):
            errors.append(f"{prefix}: phone detected; run the redact command")
        if TOKEN.search(raw):
            errors.append(f"{prefix}: token/cookie detected; run the redact command")
        if any(marker in raw.lower() for marker in FULL_PAGE_MARKERS):
            errors.append(f"{prefix}: full-page text detected; use structured capture")
        if contains_identity_field(event):
            errors.append(
                f"{prefix}: direct identity field detected; remove demographic/patientName/realName/accountId"
            )
        if has_absolute_personal_path(raw):
            errors.append(f"{prefix}: absolute personal path detected; use run-relative evidence paths")
        for block_key in OBSERVATION_BLOCKS:
            block = event.get(block_key)
            if isinstance(block, dict) and "text" in block:
                errors.append(f"{prefix}: {block_key}.text is not allowed")

        if case is None:
            continue
        case_tools[str(case)].append((index, tool))
        if tool == "chart_snapshot":
            snapshots[str(case)].append(index)
            for problem in validate_chart(event.get("output")):
                errors.append(f"{prefix}: invalid chart_snapshot: {problem}")
        if tool == "case_submitted":
            submitted[str(case)].append(index)

    if len(run_ids) > 1:
        errors.append("mixed runId values in one trace")
    for case, items in case_tools.items():
        if len(snapshots[case]) > 1:
            errors.append(f"case {case}: {len(snapshots[case])} chart_snapshot events; expected exactly one")
        if len(submitted[case]) > 1:
            errors.append(f"case {case}: submitted {len(submitted[case])} times")
        if not submitted[case]:
            continue
        submit_index = submitted[case][0]
        if not snapshots[case]:
            errors.append(f"case {case}: submitted without a chart_snapshot event")
        elif snapshots[case][0] > submit_index:
            errors.append(f"case {case}: chart_snapshot is written after case_submitted")
        trailing = [tool for index, tool in items if index > submit_index and tool not in ("error", "handoff")]
        if trailing:
            errors.append(
                f"case {case}: {len(trailing)} case event(s) after case_submitted ({', '.join(sorted(set(trailing)))})"
            )
    return errors, warnings


def validate_file(path: Path | str) -> dict[str, Any]:
    """Validate a JSONL file and return a JSON-serializable result."""
    events = load_jsonl(path)
    errors, warnings = validate(events)
    return {"events": len(events), "errors": errors, "warnings": warnings}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="clinic-eval validate", description="Validate a trace against schema v1")
    parser.add_argument("trace", type=Path)
    args = parser.parse_args(argv)
    result = validate_file(args.trace)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 1 if result["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
