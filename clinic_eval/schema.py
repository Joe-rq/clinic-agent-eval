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

from typing import Any, NamedTuple

from .common import is_nonnegative_number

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

# Item keys the clinic computes itself, so the agent's input never carries them.
CLINIC_DERIVED_FIELDS = {"prescriptions": ("doseUnit", "quantity", "quantityUnit")}

TEST_STATUSES = ("resulted", "pending")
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
    """Return the event type: an explicit ``type`` wins, otherwise ``tool``."""
    return str(event.get("type") or event.get("tool") or "unknown")


def compared_fields(target: str) -> tuple[str, ...]:
    """Item keys the agent controls; keys the clinic derives are left out."""
    derived = CLINIC_DERIVED_FIELDS.get(target, ())
    return tuple(key for key in LIST_ITEM_KEYS.get(target, ()) if key not in derived)


def budget_exhausted(event: dict[str, Any]) -> bool:
    """True when an event records that the case ran out of its time budget."""
    output = event.get("output")
    return isinstance(output, dict) and output.get("timeBudgetExhausted") is True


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
    problems += _invalid_enums(chart, "tests", "status", TEST_STATUSES)
    problems += _invalid_enums(chart, "diagnosis", "certainty", CERTAINTY_VALUES)
    if "remainingSeconds" in chart and chart["remainingSeconds"] is not None:
        if not is_nonnegative_number(chart["remainingSeconds"]):
            problems.append("remainingSeconds must be a nonnegative number or null")
    if "timeBudgetExhausted" in chart and not isinstance(chart["timeBudgetExhausted"], bool):
        problems.append("timeBudgetExhausted must be a boolean")
    return problems


def _invalid_enums(chart: dict[str, Any], field: str, key: str, allowed: tuple[str, ...]) -> list[str]:
    items = chart.get(field)
    if not isinstance(items, list):
        return []
    return [
        f"{field}[{position}] has invalid {key} {item.get(key)!r}"
        for position, item in enumerate(items)
        if isinstance(item, dict) and item.get(key) not in allowed
    ]
