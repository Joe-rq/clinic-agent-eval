"""Trace schema v1: event envelope, tool vocabulary and chart snapshot layout.

Every event is one line of JSON with the same envelope::

    {"ts": "...", "runId": "...", "caseId": "case-1", "actionId": "a-0001",
     "tool": "question_asked", "input": {"question": "..."}, "output": {...},
     "durationMs": 12, "status": "success", "errorCode": null}

``tool`` doubles as the event type. Run-level events carry ``caseId: null``.
The authoritative record of a case is its ``chart_snapshot``: the final chart
state written by the clinic, not by the agent. Grading reads the snapshot and
the server-side event log, never the agent's own account of its work.
"""

from __future__ import annotations

import re
from typing import Any, NamedTuple

from .common import is_nonnegative_number, is_number
from .privacy import mask_text

REQUIRED_EVENT_KEYS = frozenset(
    {"ts", "runId", "caseId", "actionId", "tool", "input", "output", "durationMs", "status", "errorCode"}
)
VALID_STATUS = frozenset({"success", "failed", "partial", "skipped"})

RUN_TOOLS = frozenset({"run_started", "run_completed"})

CASE_TOOLS = frozenset(
    {
        "chart_read",
        "question_asked",
        "catalog_search",
        "tests_ordered",
        "results_read",
        "diagnosis_saved",
        "prescriptions_issued",
        "treatments_issued",
        "instructions_saved",
        "chart_snapshot",
        "case_submitted",
    }
)

# May appear at run level or inside a case, including after submission.
ANYWHERE_TOOLS = frozenset({"error", "handoff"})

KNOWN_TOOLS = RUN_TOOLS | CASE_TOOLS | ANYWHERE_TOOLS

CHART_TEXT_FIELDS = (
    "chiefComplaint",
    "history",
    "pastHistory",
    "familyHistory",
    "allergy",
    "physicalExam",
    "instructions",
)
CHART_LIST_FIELDS = ("tests", "diagnosis", "prescriptions", "treatments")
CHART_META_FIELDS = ("remainingSeconds", "timeBudgetExhausted")
CHART_FIELDS = CHART_TEXT_FIELDS + CHART_LIST_FIELDS + CHART_META_FIELDS

# A final chart without these was not interviewed properly.
REQUIRED_CHART_FIELDS = ("allergy", "chiefComplaint", "history")

LIST_ITEM_KEYS = {
    "tests": ("name", "status", "result"),
    "diagnosis": ("name", "certainty"),
    "prescriptions": ("medication", "route", "dose", "doseUnit", "frequency", "days", "quantity", "quantityUnit"),
    "treatments": ("name", "frequency", "total"),
}

# Item keys the clinic fills in itself: the outcome of a test, the dispensed
# form and amount of a drug. The agent's input never carries them.
CLINIC_DERIVED_FIELDS = {
    "tests": ("status", "result"),
    "prescriptions": ("doseUnit", "quantity", "quantityUnit"),
}

RESULTED = "resulted"
PENDING = "pending"
TEST_STATUSES = (RESULTED, PENDING)
CERTAINTY_VALUES = ("confirmed", "possible")


class WriteTool(NamedTuple):
    """A tool that writes to the chart: where it lands and how it is applied."""

    target: str  # chart field
    input_key: str  # key of the planned payload inside ``input``
    mode: str  # "append": rows are added; "replace": the whole field is overwritten
    scalar_key: str = ""  # set when the planned rows are plain values rather than objects


WRITE_TOOLS = {
    "tests_ordered": WriteTool("tests", "names", "append", scalar_key="name"),
    "prescriptions_issued": WriteTool("prescriptions", "rows", "append"),
    "treatments_issued": WriteTool("treatments", "items", "append"),
    "diagnosis_saved": WriteTool("diagnosis", "items", "replace"),
    "instructions_saved": WriteTool("instructions", "instructions", "replace"),
}


def event_type(event: dict[str, Any]) -> str:
    """Return the event type: an explicit ``type`` wins, otherwise ``tool``.

    A value that is not a non-empty string (an invalid event) is named
    ``unknown``; error messages must never repeat the raw content.
    """
    for key in ("type", "tool"):
        value = event.get(key)
        if isinstance(value, str) and value:
            return value
    return "unknown"


def case_id(event: dict[str, Any]) -> str | None:
    """The case an event belongs to; ``None`` for run-level events."""
    value = event.get("caseId")
    return value if isinstance(value, str) and value.strip() else None


def compared_fields(target: str) -> tuple[str, ...]:
    """Item keys the agent controls; keys the clinic derives are left out."""
    derived = CLINIC_DERIVED_FIELDS.get(target, ())
    return tuple(key for key in LIST_ITEM_KEYS.get(target, ()) if key not in derived)


def snapshot_of(event: dict[str, Any]) -> dict[str, Any] | None:
    """The chart written by a successful ``chart_snapshot`` event, if there is one."""
    output = event.get("output")
    if (
        event_type(event) == "chart_snapshot"
        and event.get("status") == "success"
        and isinstance(output, dict)
        and output
    ):
        return output
    return None


def is_submission(event: dict[str, Any]) -> bool:
    """True for a submission the clinic accepted.

    A ``case_submitted`` event that failed records a rejected attempt, not a
    submission; the agent may ask again and submit later.
    """
    return event_type(event) == "case_submitted" and event.get("status") == "success"


def budget_exhausted(event: dict[str, Any]) -> bool:
    """True when a successful snapshot or submission records that the time budget ran out.

    A failed attempt's flag says nothing about the submission that counts.
    """
    kind = event_type(event)
    if kind == "chart_snapshot":
        output = snapshot_of(event)
    elif kind == "case_submitted":
        output = event.get("output") if is_submission(event) else None
    else:
        output = None
    return isinstance(output, dict) and output.get("timeBudgetExhausted") is True


_NUMERIC_TEXT = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)\Z", re.ASCII)


def _is_dose(value: Any) -> bool:
    """A dose as the clinic archives it: a finite number or a plain decimal string up to 40 chars."""
    if isinstance(value, str):
        text = value.strip()
        return 0 < len(text) <= 40 and _NUMERIC_TEXT.fullmatch(text) is not None
    return is_number(value)


def _is_nonnegative(value: Any) -> bool:
    return is_nonnegative_number(value)


def _is_string(value: Any) -> bool:
    return isinstance(value, str)


def _is_string_or_null(value: Any) -> bool:
    return value is None or isinstance(value, str)


def _is_integer(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


# What each snapshot list item field may hold, matching what the clinic archives.
_CHART_ITEM_TYPES: dict[str, dict[str, tuple[str, Any]]] = {
    "tests": {
        "name": ("a string", _is_string),
        "result": ("a string or null", _is_string_or_null),
    },
    "diagnosis": {
        "name": ("a string", _is_string),
    },
    "prescriptions": {
        "medication": ("a string", _is_string),
        "route": ("a string", _is_string),
        "dose": ("a number or numeric string", _is_dose),
        "doseUnit": ("a string", _is_string),
        "frequency": ("a string", _is_string),
        "days": ("an integer", _is_integer),
        "quantity": ("a nonnegative number", _is_nonnegative),
        "quantityUnit": ("a string", _is_string),
    },
    "treatments": {
        "name": ("a string", _is_string),
        "frequency": ("a string", _is_string),
        "total": ("a nonnegative number", _is_nonnegative),
    },
}


def chart_item_value_problem(field: str, key: str, value: Any) -> str | None:
    """Describe why a snapshot list item value is invalid for ``field.key``, or None when valid.

    Shared by snapshot validation and the rubric ``list_includes`` parser so a
    condition can never require a value no valid snapshot can hold.
    """
    if field == "tests" and key == "status":
        return None if isinstance(value, str) and value in TEST_STATUSES else "resulted or pending"
    if field == "diagnosis" and key == "certainty":
        return None if isinstance(value, str) and value in CERTAINTY_VALUES else "confirmed or possible"
    spec = _CHART_ITEM_TYPES.get(field, {}).get(key)
    if spec is None:
        return None
    expected, check = spec
    return None if check(value) else expected


def _invalid_item_types(chart: dict[str, Any], field: str, position: int, item: dict[str, Any]) -> list[str]:
    problems: list[str] = []
    for key, (expected, check) in _CHART_ITEM_TYPES.get(field, {}).items():
        if key in item and not check(item[key]):
            problems.append(f"{field}[{position}].{key} must be {expected}, not {_enum_text(item[key])}")
    return problems


def validate_chart(chart: Any) -> list[str]:
    """Return a list of problems with a chart snapshot (empty when valid)."""
    if not isinstance(chart, dict):
        return ["chart must be an object"]
    problems: list[str] = []
    missing = sorted(field for field in CHART_FIELDS if field not in chart)
    if missing:
        problems.append(f"missing fields {missing}")
    for field in CHART_TEXT_FIELDS:
        if field in chart and not isinstance(chart[field], str):
            problems.append(f"{field} must be a string")
    for field in CHART_LIST_FIELDS:
        if field not in chart:
            continue
        if not isinstance(chart[field], list):
            problems.append(f"{field} must be a list")
            continue
        for position, item in enumerate(chart[field]):
            if not isinstance(item, dict):
                problems.append(f"{field}[{position}] must be an object")
                continue
            absent = sorted(key for key in LIST_ITEM_KEYS[field] if key not in item)
            if absent:
                problems.append(f"{field}[{position}] is missing keys {absent}")
            problems += _invalid_item_types(chart, field, position, item)
    problems += _invalid_enums(chart, "tests", "status", TEST_STATUSES)
    problems += _invalid_enums(chart, "diagnosis", "certainty", CERTAINTY_VALUES)
    problems += budget_problems(chart)
    return problems


def budget_problems(output: Any) -> list[str]:
    """Problems with the time-budget fields of a snapshot or a submission."""
    if not isinstance(output, dict):
        return []
    problems: list[str] = []
    if "remainingSeconds" in output and output["remainingSeconds"] is not None:
        if not is_nonnegative_number(output["remainingSeconds"]):
            problems.append("remainingSeconds must be a nonnegative number or null")
    if "timeBudgetExhausted" in output and not isinstance(output["timeBudgetExhausted"], bool):
        problems.append("timeBudgetExhausted must be a boolean")
    return problems


def _enum_text(value: Any) -> str:
    """An enum value for a problem message: a short string by repr, anything else by type only.

    Masking comes before shortening: a secret cut at 60 characters would no
    longer match its pattern and would be shown as it is.
    """
    if isinstance(value, str):
        value = mask_text(value)
        return repr(value if len(value) <= 60 else value[:60] + "…")
    return f"<{type(value).__name__}>"


def _invalid_enums(chart: dict[str, Any], field: str, key: str, allowed: tuple[str, ...]) -> list[str]:
    items = chart.get(field)
    if not isinstance(items, list):
        return []
    return [
        f"{field}[{position}] has invalid {key} {_enum_text(item.get(key))}"
        for position, item in enumerate(items)
        if isinstance(item, dict) and key in item and item.get(key) not in allowed
    ]
