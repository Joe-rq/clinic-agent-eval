"""Builders for synthetic traces. Nothing here resembles a real patient.

Strings that look like contact details are assembled at run time so that the
test sources themselves stay clean under ``leak-scan``.
"""

from __future__ import annotations

from typing import Any

EMAIL_LIKE = "person@" + "corp.example"
PHONE_LIKE = "138" + "00138000"
TOKEN_LIKE = "sk-" + "a" * 20
PERSONAL_PATH_LIKE = "/" + "Users/" + "someone/out.png"
WINDOWS_PATH_LIKE = "C:" + "\\Users\\" + "someone\\out.png"
UNC_PATH_LIKE = "\\\\" + "server\\share\\out.png"
FULL_PAGE_LIKE = "<" + "!doctype html><html><body>x</body></html>"


def ts(seconds: float = 0.0) -> str:
    """A UTC timestamp ``seconds`` after a fixed epoch, on a fixed date."""
    total = int(seconds)
    minutes, remainder = divmod(total, 60)
    hours, minutes = divmod(minutes, 60)
    return f"2026-01-01T{hours:02d}:{minutes:02d}:{remainder:02d}.000Z"


def envelope(tool: str, case_id: Any = "case-1", action: str = "a-1", **overrides: Any) -> dict[str, Any]:
    event: dict[str, Any] = {
        "ts": ts(0),
        "runId": "run-test",
        "caseId": case_id,
        "actionId": action,
        "tool": tool,
        "input": {},
        "output": {},
        "durationMs": 10,
        "status": "success",
        "errorCode": None,
    }
    event.update(overrides)
    return event


def prescription(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "medication": "med-alpha",
        "route": "口服",
        "dose": 2,
        "doseUnit": "片",
        "frequency": "每日2次",
        "days": 3,
        "quantity": 1,
        "quantityUnit": "盒",
    }
    row.update(overrides)
    return row


def treatment(**overrides: Any) -> dict[str, Any]:
    item: dict[str, Any] = {"name": "proc-alpha", "frequency": "单次", "total": 1}
    item.update(overrides)
    return item


def chart(**overrides: Any) -> dict[str, Any]:
    """A valid, empty chart snapshot."""
    snapshot: dict[str, Any] = {
        "chiefComplaint": "",
        "history": "",
        "pastHistory": "",
        "familyHistory": "",
        "allergy": "",
        "physicalExam": "",
        "instructions": "",
        "tests": [],
        "diagnosis": [],
        "prescriptions": [],
        "treatments": [],
        "remainingSeconds": 100,
        "timeBudgetExhausted": False,
    }
    snapshot.update(overrides)
    return snapshot


def valid_case(suffix: str = "a", snapshot: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """A minimal well-formed case: a question, a snapshot, a submission."""
    return [
        envelope("question_asked", action=f"{suffix}-1", input={"question": "哪里不舒服？"}, output={"reply": "咳嗽"}),
        envelope("chart_snapshot", action=f"{suffix}-2", output=snapshot if snapshot is not None else chart()),
        envelope(
            "case_submitted",
            action=f"{suffix}-3",
            output={"timeBudgetExhausted": False, "remainingSeconds": 100},
        ),
    ]


def valid_trace() -> list[dict[str, Any]]:
    return [envelope("run_started", case_id=None, action="run-0", input={"caseIds": ["case-1"]}), *valid_case()]
