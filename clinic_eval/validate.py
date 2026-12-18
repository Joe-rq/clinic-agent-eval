"""Validate a trace against schema v1.

Three groups of checks run over every event: envelope integrity (required
fields and their types, status, timestamps, unique action ids), privacy (see
``privacy``) and case structure (a case may only be submitted after its
``chart_snapshot`` was written).
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from pathlib import Path
from typing import Any

from . import PROG
from .common import emit_json, is_naive_ts, is_nonnegative_number, load_jsonl, try_parse_ts
from .failures import HARNESS_FAILURES
from .privacy import mask_text, privacy_problems
from .schema import (
    ANYWHERE_TOOLS,
    CASE_TOOLS,
    KNOWN_TOOLS,
    LIST_ITEM_KEYS,
    REQUIRED_EVENT_KEYS,
    RUN_TOOLS,
    VALID_STATUS,
    WRITE_TOOLS,
    WriteTool,
    budget_problems,
    event_type,
    is_submission,
    validate_chart,
)

# kind -> (what was found, what to do about it)
PRIVACY_MESSAGES = {
    "email": ("email detected", "run the redact command"),
    "phone": ("phone detected", "run the redact command"),
    "token": ("token/cookie detected", "run the redact command"),
    "personal_path": ("absolute personal path detected", "run the redact command"),
    "identity": ("direct identity field detected", "run the redact command"),
    "raw_text": ("raw page dump under a text key", "run the redact command"),
    "invalid_unicode": ("unpaired surrogate character", "run the redact command"),
    "full_page": ("full-page text detected", "capture structured fields instead"),
}


def _shown(value: Any) -> str:
    """A value for an error message: sensitive parts masked, absurd length cut.

    A container is named by its type only: its content can hold anything.
    """
    if isinstance(value, str):
        text = mask_text(value)
    elif value is None or isinstance(value, (bool, int, float)):
        text = mask_text(repr(value))
    else:
        return f"<{type(value).__name__}>"
    return text if len(text) <= 60 else text[:60] + "…"


def _accepted_problems(event: dict[str, Any], spec: WriteTool) -> list[str]:
    """Problems with ``output.accepted`` of an appending write tool.

    The analyzer aligns planned rows with archived rows through these
    indices; a malformed list would silently switch the E13 audit off.
    """
    source = event.get("input")
    rows = source.get(spec.input_key) if isinstance(source, dict) else None
    count = len(rows) if isinstance(rows, list) else 0
    output = event.get("output")
    accepted = output.get("accepted") if isinstance(output, dict) else None
    if not isinstance(accepted, list):
        return ["accepted must be a list"]
    problems: list[str] = []
    seen: set[int] = set()
    for position, item in enumerate(accepted):
        index = item.get("index") if isinstance(item, dict) else None
        if isinstance(index, bool) or not isinstance(index, int):
            problems.append(f"accepted[{position}].index must be an integer")
        elif not 0 <= index < count:
            problems.append(f"accepted[{position}].index {index} is out of range")
        elif index in seen:
            problems.append(f"accepted[{position}].index {index} is repeated")
        else:
            seen.add(index)
    return problems


def validate(events: list[dict[str, Any]]) -> tuple[list[str], list[str]]:
    """Return ``(errors, warnings)``. An empty error list means the trace is valid."""
    errors: list[str] = []
    warnings: list[str] = []
    if not events:
        warnings.append("empty trace")
    seen_action_ids: set[str] = set()
    run_ids: set[str] = set()
    last_ts: Any = None
    case_tools: dict[str, list[tuple[int, str]]] = defaultdict(list)

    for index, event in enumerate(events, start=1):
        prefix = f"event {index}"
        missing = sorted(REQUIRED_EVENT_KEYS - event.keys())
        if missing:
            errors.append(f"{prefix}: missing fields {missing}")

        if not is_nonnegative_number(event.get("durationMs")):
            errors.append(f"{prefix}: durationMs must be a nonnegative number")

        tool = event_type(event)
        raw_tool = event.get("tool")
        if not isinstance(raw_tool, str) or not raw_tool.strip():
            errors.append(f"{prefix}: tool must be a non-empty string")
        explicit_type = event.get("type")
        if explicit_type is not None and (not isinstance(explicit_type, str) or not explicit_type.strip()):
            errors.append(f"{prefix}: type must be a non-empty string")
        for field in ("input", "output"):
            if field in event and not isinstance(event[field], dict):
                errors.append(f"{prefix}: {field} must be an object")

        action_id = event.get("actionId")
        if not isinstance(action_id, str) or not action_id.strip():
            errors.append(f"{prefix}: actionId must be a non-empty string")
        elif action_id in seen_action_ids:
            errors.append(f"{prefix}: duplicate actionId {_shown(action_id)}")
        else:
            seen_action_ids.add(action_id)

        run_id = event.get("runId")
        if run_id is not None and (not isinstance(run_id, str) or not run_id.strip()):
            errors.append(f"{prefix}: runId must be null or a non-empty string")
        elif isinstance(run_id, str):
            run_ids.add(run_id)

        stamp = try_parse_ts(event.get("ts"))
        if stamp is None:
            detail = "timestamp must include timezone" if is_naive_ts(event.get("ts")) else "invalid or missing ts"
            errors.append(f"{prefix}: {detail}")
        elif last_ts is not None and stamp < last_ts:
            errors.append(f"{prefix}: timestamp is earlier than the previous event")
        else:
            last_ts = stamp

        status = event.get("status")
        if not isinstance(status, str) or status not in VALID_STATUS:
            errors.append(f"{prefix}: invalid status {_shown(status)}")
        elif status == "failed" and not event.get("errorCode"):
            warnings.append(f"{prefix}: failed event missing errorCode")
        error_code = event.get("errorCode")
        if error_code is not None and (not isinstance(error_code, str) or not error_code.strip()):
            errors.append(f"{prefix}: errorCode must be null or a non-empty string")
        if "source" in event:
            source = event.get("source")
            if not isinstance(source, str) or not source.strip():
                errors.append(f"{prefix}: source must be a non-empty string")
            elif source not in ("server", "agent"):
                warnings.append(f"{prefix}: unknown event source {_shown(source)!r}")

        if tool not in KNOWN_TOOLS:
            warnings.append(f"{prefix}: unknown tool {_shown(tool)!r}")
        tagged = event.get("failureId")
        if tagged is not None and not isinstance(tagged, str):
            errors.append(f"{prefix}: failureId must be a string")
        elif isinstance(tagged, str) and not tagged.strip():
            errors.append(f"{prefix}: failureId must be a non-empty string")
        elif isinstance(tagged, str) and tagged not in HARNESS_FAILURES:
            warnings.append(f"{prefix}: unknown failureId {_shown(tagged)!r}")

        raw_case = event.get("caseId")
        case = raw_case if isinstance(raw_case, str) and raw_case.strip() else None
        if raw_case is not None and case is None:
            errors.append(f"{prefix}: caseId must be null or a non-empty string")
        if tool in RUN_TOOLS and case is not None:
            errors.append(f"{prefix}: run-level tool {_shown(tool)!r} must have caseId null")
        if tool in CASE_TOOLS and raw_case is None:
            errors.append(f"{prefix}: case tool {_shown(tool)!r} requires caseId")

        for kind, path in privacy_problems(event):
            found, advice = PRIVACY_MESSAGES[kind]
            errors.append(f"{prefix}: {found} at {path}; {advice}")

        if case is not None:
            case_tools[case].append((index, tool))
            if tool == "chart_snapshot":
                if status != "success":
                    errors.append(f"{prefix}: chart_snapshot must have status success")
                for problem in validate_chart(event.get("output")):
                    errors.append(f"{prefix}: invalid chart_snapshot: {_shown(problem)}")
            if tool == "case_submitted":
                for problem in budget_problems(event.get("output")):
                    errors.append(f"{prefix}: {_shown(problem)}")
        spec = WRITE_TOOLS.get(tool)
        if spec is not None and spec.mode == "append":
            output = event.get("output") if isinstance(event.get("output"), dict) else {}
            accepted = output.get("accepted")
            if status in ("success", "partial"):
                for problem in _accepted_problems(event, spec):
                    errors.append(f"{prefix}: {_shown(problem)}")
            elif "accepted" in output and not isinstance(accepted, list):
                errors.append(f"{prefix}: accepted must be a list")
            elif isinstance(accepted, list) and accepted:
                errors.append(f"{prefix}: accepted rows on a {_shown(status)} event")
        if spec is not None and spec.mode == "replace" and status == "success":
            source = event.get("input") if isinstance(event.get("input"), dict) else {}
            if spec.input_key not in source:
                errors.append(f"{prefix}: {_shown(tool)} needs input.{spec.input_key}")
            elif spec.target in LIST_ITEM_KEYS and not isinstance(source[spec.input_key], list):
                errors.append(f"{prefix}: input.{spec.input_key} must be a list")
            elif spec.target not in LIST_ITEM_KEYS and not isinstance(source[spec.input_key], str):
                errors.append(f"{prefix}: input.{spec.input_key} must be a string")

    if len(run_ids) > 1:
        errors.append("mixed runId values in one trace")
    for case, items in case_tools.items():
        name = _shown(case)
        snapshots = [index for index, tool in items if tool == "chart_snapshot"]
        submits = [index for index, tool in items if tool == "case_submitted" and is_submission(events[index - 1])]
        if len(snapshots) > 1:
            errors.append(f"case {name}: {len(snapshots)} chart_snapshot events; expected exactly one")
        if len(submits) > 1:
            errors.append(f"case {name}: submitted {len(submits)} times")
        if snapshots:
            # After the snapshot the chart is frozen: only the submission, an
            # error or a handoff may still mention the case, no other tool.
            frozen = sorted(
                {
                    _shown(tool)
                    for index, tool in items
                    if index > snapshots[0]
                    and tool not in ("chart_snapshot", "case_submitted")
                    and tool not in ANYWHERE_TOOLS
                }
            )
            if frozen:
                errors.append(f"case {name}: case events after chart_snapshot ({', '.join(frozen)})")
        if not submits:
            continue
        if not snapshots:
            errors.append(f"case {name}: submitted without a chart_snapshot event")
        elif snapshots[0] > submits[0]:
            errors.append(f"case {name}: chart_snapshot is written after case_submitted")
        trailing = sorted({_shown(tool) for index, tool in items if index > submits[0] and tool not in ANYWHERE_TOOLS})
        if trailing:
            errors.append(f"case {name}: case events after case_submitted ({', '.join(trailing)})")
    return errors, warnings


def validate_file(path: Path | str) -> dict[str, Any]:
    """Validate a JSONL file and return a JSON-serializable result."""
    events = load_jsonl(path)
    errors, warnings = validate(events)
    return {"events": len(events), "errors": errors, "warnings": warnings}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog=f"{PROG} validate", description="Validate a trace against schema v1")
    parser.add_argument("trace", type=Path)
    args = parser.parse_args(argv)
    result = validate_file(args.trace)
    emit_json(result, indent=2)
    return 1 if result["errors"] else 0
