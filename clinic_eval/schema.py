"""Trace schema v1: event envelope, tool vocabulary and chart snapshot layout.

Every event is one line of JSON with the same envelope::

    {"ts": "...", "runId": "...", "caseId": "case-1", "actionId": "a-0001",
     "tool": "question_asked", "input": {}, "output": {},
     "durationMs": 12, "status": "success", "errorCode": null}

``tool`` doubles as the event type. Run-level events carry ``caseId: null``.
The authoritative record of a case is its ``chart_snapshot``: the final chart
state written by the clinic, not by the agent. Grading reads the snapshot and
the server-side event log, never the agent's own account of its work.
"""

from __future__ import annotations

from typing import Any

SCHEMA_VERSION = "1.0"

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
        "error",
        "handoff",
    }
)

KNOWN_TOOLS = RUN_TOOLS | CASE_TOOLS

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

LIST_ITEM_KEYS = {
    "tests": ("name", "status", "result"),
    "diagnosis": ("name", "certainty"),
    "prescriptions": ("medication", "route", "dose", "doseUnit", "frequency", "days", "quantity", "quantityUnit"),
    "treatments": ("name", "frequency", "total"),
}


def event_type(event: dict[str, Any]) -> str:
    """Return the event type: an explicit ``type`` wins, otherwise ``tool``."""
    return str(event.get("type") or event.get("tool") or "unknown")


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
        items = chart.get(field)
        if field not in chart:
            continue
        if not isinstance(items, list):
            problems.append(f"{field} must be a list")
            continue
        required = LIST_ITEM_KEYS[field]
        for position, item in enumerate(items):
            if not isinstance(item, dict):
                problems.append(f"{field}[{position}] must be an object")
                continue
            absent = sorted(key for key in required if key not in item)
            if absent:
                problems.append(f"{field}[{position}] is missing keys {absent}")
    remaining = chart.get("remainingSeconds")
    if "remainingSeconds" in chart and remaining is not None:
        if isinstance(remaining, bool) or not isinstance(remaining, (int, float)) or remaining < 0:
            problems.append("remainingSeconds must be a nonnegative number or null")
    if "timeBudgetExhausted" in chart and not isinstance(chart["timeBudgetExhausted"], bool):
        problems.append("timeBudgetExhausted must be a boolean")
    return problems
