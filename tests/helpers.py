"""Builders for synthetic traces. Nothing here resembles a real patient.

Strings that look like contact details or credentials are assembled at run
time so that the test sources themselves stay clean under ``leak-scan``.
"""

from __future__ import annotations

import contextlib
import io
from typing import Any

from clinic_eval.cli import main as cli_main

EMAIL_LIKE = "person@" + "corp.example"
PHONE_LIKE = "138" + "00138000"
TOKEN_LIKE = "sk-" + "a" * 20
PERSONAL_PATH_LIKE = "/" + "Users/" + "someone/out.png"
WINDOWS_PATH_LIKE = "C:" + "\\Users\\" + "someone\\out.png"
UNC_PATH_LIKE = "\\\\" + "server\\share\\out.png"
FULL_PAGE_LIKE = "<" + "!doctype html><html><body>x</body></html>"
PRIVATE_KEY_LIKE = "-----BEGIN " + "PRIVATE KEY-----" + "\n" + "ZmFrZQ==" * 3 + "\n" + "-----END " + "PRIVATE KEY-----"
LONE_SURROGATE = chr(0xD800)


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


def test_item(name: str, status: str = "resulted", result: Any = "ok") -> dict[str, Any]:
    return {"name": name, "status": status, "result": result}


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


def complete(**overrides: Any) -> dict[str, Any]:
    """A snapshot whose interview is complete, so no E12 audit fires."""
    snapshot = chart(chiefComplaint="咳嗽两天", history="两天前开始咳嗽", allergy="否认药物过敏史")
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


def issued(*rows: dict[str, Any], accepted: tuple[int, ...] | None = None) -> dict[str, Any]:
    """A ``prescriptions_issued`` event; ``accepted`` lists the input rows the clinic took (all by default)."""
    accepted = tuple(range(len(rows))) if accepted is None else accepted
    return envelope(
        "prescriptions_issued",
        action="rx-1",
        input={"rows": list(rows)},
        output={"accepted": [{"index": index, "row": rows[index]} for index in accepted], "rejected": []},
    )


def tests_ordered(*names: str) -> dict[str, Any]:
    return envelope(
        "tests_ordered",
        action="o-1",
        input={"names": list(names)},
        output={"accepted": [{"index": index, "name": name} for index, name in enumerate(names)], "rejected": []},
    )


def case_with(snapshot: dict[str, Any], *before: dict[str, Any]) -> list[dict[str, Any]]:
    """A submitted case with one question, then ``before``, then snapshot and submission."""
    question = envelope("question_asked", action="q-1", input={"question": "多久了？"})
    return [question, *before, *valid_case(snapshot=snapshot)[1:]]


def consistent_case() -> list[dict[str, Any]]:
    """A case in which every write matches the snapshot: it must raise no audit finding."""
    rows = [prescription(), prescription(medication="med-beta")]
    items = [treatment(), treatment(name="proc-beta", frequency="每日1次", total=3)]
    return case_with(
        complete(
            prescriptions=rows,
            treatments=items,
            tests=[test_item("test-alpha"), test_item("test-beta", "pending", None)],
            diagnosis=[{"name": "dx-alpha", "certainty": "confirmed"}],
            instructions="多饮水",
        ),
        tests_ordered("test-alpha", "test-beta"),
        issued(*rows),
        envelope(
            "treatments_issued",
            action="t-1",
            input={"items": items},
            output={"accepted": [{"index": index, "item": item} for index, item in enumerate(items)], "rejected": []},
        ),
        envelope("diagnosis_saved", action="d-1", input={"items": [{"name": "dx-alpha"}]}, output={"diagnosis": []}),
        envelope(
            "instructions_saved", action="i-1", input={"instructions": "多饮水"}, output={"instructions": "多饮水"}
        ),
    )


def run_cli(*arguments: str) -> tuple[int, str]:
    """Run the command line with stdout and stderr captured."""
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(buffer):
        code = cli_main(list(arguments))
    return code, buffer.getvalue()


def case_document(**overrides: Any) -> dict[str, Any]:
    """A synthetic CaseSpec document; nothing here names a real patient."""
    document: dict[str, Any] = {
        "caseId": "case-demo",
        "title": "合成病例：咳嗽",
        "presentation": "咳嗽两天",
        "initialChart": {
            "chiefComplaint": "咳嗽两天",
            "history": "两天前开始咳嗽",
            "allergy": "否认药物过敏史",
        },
        "catalog": {
            "tests": [{"name": "test-alpha", "synonyms": ["血常规", "cbc"], "category": "lab"}],
            "diagnoses": [{"name": "dx-alpha", "synonyms": ["上呼吸道感染"], "category": "resp"}],
            "medications": [
                {
                    "name": "med-alpha",
                    "synonyms": ["止咳药"],
                    "category": "drug",
                    "doseUnit": "片",
                    "quantityUnit": "盒",
                    "packSize": 10,
                    "unitsPerDose": 1,
                }
            ],
            "treatments": [{"name": "proc-alpha", "synonyms": [], "category": "care"}],
        },
        "patientScript": [
            {"match": "咳", "reply": "咳了两天。", "topic": "cough"},
            {"match": "过敏", "reply": "没有过敏。", "topic": "allergy"},
        ],
        "results": {"test-alpha": {"text": "未见异常", "delayMs": 2000}},
        "fallbackReply": "我不太清楚。",
    }
    document.update(overrides)
    return document


def make_case(**overrides: Any) -> Any:
    from clinic_eval.casefile import parse_case

    return parse_case(case_document(**overrides))


def leaf(kind: str, target: str, **params: Any) -> dict[str, Any]:
    """A rubric condition leaf."""
    return {"kind": kind, "target": target, "params": params}


def group(op: str, *conditions: Any) -> dict[str, Any]:
    """An ``and`` / ``or`` condition group."""
    return {"op": op, "conditions": list(conditions)}


def criterion(identifier: str = "c1", **overrides: Any) -> dict[str, Any]:
    """A rubric criterion; the default condition matches ``complete()``."""
    entry: dict[str, Any] = {
        "id": identifier,
        "title": f"判据 {identifier}",
        "clinicalImpact": 1,
        "taskCentrality": 1,
        "category": "assessment",
        "conditions": leaf("field_equals", "allergy", value="否认药物过敏史"),
    }
    entry.update(overrides)
    return entry


def rubric_document(*criteria: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    """A synthetic rubric document targeting ``case-1``."""
    document: dict[str, Any] = {
        "rubricId": "rubric-demo",
        "caseId": "case-1",
        "version": 1,
        "criteria": list(criteria) if criteria else [criterion()],
    }
    document.update(overrides)
    return document


def freeze_rubric(document: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of a draft rubric document with ``frozen`` and its hash set."""
    from clinic_eval.rubric import parse_rubric

    rubric = parse_rubric(document, verify_hash=False)
    frozen = dict(document)
    frozen["frozen"] = True
    frozen["hash"] = rubric.hash
    return frozen
