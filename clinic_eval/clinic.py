"""The mock clinic session engine: one case, one chart, one server-written trace.

Every call an agent makes goes through ``Session.invoke``. The engine applies
it to the chart, writes the authoritative trace event, and answers. The
``chart_snapshot`` event is written by the engine at submission, never by the
agent: grading reads the chart the clinic archived, not the agent's account.
"""

from __future__ import annotations

import copy
import json
import math
import re
import threading
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .casefile import CATALOG_KINDS, CaseSpec, CatalogItem, doses_per_day
from .common import is_number, write_text
from .schema import CERTAINTY_VALUES, CHART_LIST_FIELDS, CHART_TEXT_FIELDS

# The tool API names an agent calls, and the trace tool each one becomes.
TOOL_ALIASES = {
    "list_chart": "chart_read",
    "ask_patient": "question_asked",
    "search_catalog": "catalog_search",
    "order_test": "tests_ordered",
    "read_results": "results_read",
    "save_diagnosis": "diagnosis_saved",
    "prescribe": "prescriptions_issued",
    "treat": "treatments_issued",
    "save_instructions": "instructions_saved",
    "submit": "case_submitted",
}
# The trace names are accepted too, so a harness that speaks schema v1 directly works.
for _trace_name in ("chart_read", "question_asked", "catalog_search", "tests_ordered", "results_read"):
    TOOL_ALIASES[_trace_name] = _trace_name
for _trace_name, _alias in (
    ("diagnosis_saved", "save_diagnosis"),
    ("prescriptions_issued", "prescribe"),
    ("treatments_issued", "treat"),
    ("instructions_saved", "save_instructions"),
    ("case_submitted", "submit"),
):
    TOOL_ALIASES[_trace_name] = TOOL_ALIASES[_alias]

_NUMERIC = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)\Z", re.ASCII)
_DEFAULT_CASE = object()


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _format_ts(moment: datetime) -> str:
    text = moment.isoformat(timespec="milliseconds")
    return text[:-6] + "Z" if text.endswith("+00:00") else text


def _as_number(value: Any) -> float | None:
    """A dose or amount as a finite float, from a number or a plain numeric string."""
    if isinstance(value, bool):
        return None
    try:
        if isinstance(value, (int, float)):
            number = float(value)
        elif isinstance(value, str) and _NUMERIC.fullmatch(value.strip()):
            number = float(value.strip())
        else:
            return None
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _response(event: dict[str, Any]) -> dict[str, Any]:
    return {"status": event["status"], "errorCode": event["errorCode"], "output": event["output"]}


class Session:
    """One mock clinic encounter: the case chart, the scripted patient and the trace.

    ``clock`` returns an aware datetime; tests pass a controllable one. The
    time budget and test result delays are measured on it, so a run is
    reproducible without sleeping.
    """

    def __init__(
        self,
        case: CaseSpec,
        run_id: str = "run-demo",
        trace_path: Path | str | None = None,
        budget_seconds: float | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if not isinstance(run_id, str) or not run_id.strip():
            raise ValueError("runId must be a non-empty string")
        budget = case.time_budget_seconds if budget_seconds is None else budget_seconds
        if not is_number(budget) or budget <= 0:
            raise ValueError("time budget must be a positive number")
        self.case = case
        self.run_id = run_id
        self.budget = float(budget)
        self._clock = clock or _utc_now
        self._trace_path = Path(trace_path) if trace_path is not None else None
        if self._trace_path is not None and self._trace_path.exists():
            raise ValueError("trace file already exists")
        self._lock = threading.RLock()
        self._events: list[dict[str, Any]] = []
        self._next_action = 0
        self._last_ts: datetime | None = None
        self._submitted = False
        self._chart: dict[str, Any] = {field: "" for field in CHART_TEXT_FIELDS}
        self._chart.update(case.initial_chart)
        self._chart["instructions"] = ""
        for field in CHART_LIST_FIELDS:
            self._chart[field] = []
        self._ordered_at: dict[str, float] = {}
        self._started_at = self._tick()
        self._record(
            "run_started",
            {"caseId": case.case_id, "timeBudgetSeconds": self.budget},
            {},
            "success",
            None,
            now=self._started_at,
            t0=time.monotonic(),
            case_id=None,
        )

    @property
    def events(self) -> list[dict[str, Any]]:
        """A copy of the events written so far."""
        return copy.deepcopy(self._events)

    @property
    def submitted(self) -> bool:
        return self._submitted

    def _tick(self) -> datetime:
        moment = self._clock()
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        if self._last_ts is not None and moment < self._last_ts:
            moment = self._last_ts
        self._last_ts = moment
        return moment

    def _elapsed(self, now: datetime) -> float:
        return max(0.0, (now - self._started_at).total_seconds())

    def _budget(self, now: datetime) -> tuple[float, bool]:
        raw = self.budget - self._elapsed(now)
        return (0.0 if raw <= 0 else round(raw, 1)), raw <= 0

    def _chart_view(self, now: datetime) -> dict[str, Any]:
        view: dict[str, Any] = {field: self._chart[field] for field in CHART_TEXT_FIELDS}
        for field in CHART_LIST_FIELDS:
            view[field] = copy.deepcopy(self._chart[field])
        remaining, exhausted = self._budget(now)
        view["remainingSeconds"] = remaining
        view["timeBudgetExhausted"] = exhausted
        return view

    def _record(
        self,
        tool: str,
        input_payload: dict[str, Any],
        output_payload: dict[str, Any],
        status: str,
        error_code: str | None,
        *,
        now: datetime,
        t0: float,
        case_id: Any = _DEFAULT_CASE,
    ) -> dict[str, Any]:
        self._next_action += 1
        event: dict[str, Any] = {
            "ts": _format_ts(now),
            "runId": self.run_id,
            "caseId": self.case.case_id if case_id is _DEFAULT_CASE else case_id,
            "actionId": f"a-{self._next_action:04d}",
            "tool": tool,
            "input": input_payload,
            "output": output_payload,
            "durationMs": round(max(0.0, (time.monotonic() - t0) * 1000), 3),
            "status": status,
            "errorCode": error_code,
        }
        self._events.append(event)
        if self._trace_path is not None:
            write_text(
                self._trace_path,
                "".join(json.dumps(item, ensure_ascii=False, allow_nan=False) + "\n" for item in self._events),
            )
        return event

    def invoke(self, action: str, payload: Any = None) -> dict[str, Any]:
        """Run one tool call. Returns ``{"status", "errorCode", "output"}``."""
        with self._lock:
            tool = TOOL_ALIASES.get(action) if isinstance(action, str) else None
            if tool is None:
                return {"status": "failed", "errorCode": "UNKNOWN_TOOL", "output": {}}
            now = self._tick()
            t0 = time.monotonic()
            if not isinstance(payload, dict):
                event = self._record(tool, {}, {}, "failed", "INVALID_PAYLOAD", now=now, t0=t0)
                return _response(event)
            if self._submitted:
                event = self._record("error", {"tool": tool}, {}, "failed", "CASE_SUBMITTED", now=now, t0=t0)
                return _response(event)
            if tool == "case_submitted":
                return self._submit(now, t0)
            return self._HANDLERS[tool](self, payload, now, t0)

    def _finish(
        self,
        tool: str,
        payload: dict[str, Any],
        output: dict[str, Any],
        accepted: int,
        rejected: int,
        now: datetime,
        t0: float,
    ) -> dict[str, Any]:
        """Record an appending write with the shared success/partial/failed rule."""
        if accepted and not rejected:
            status, code = "success", None
        elif accepted:
            status, code = "partial", None
        else:
            status, code = "failed", "ALL_REJECTED"
        return _response(self._record(tool, payload, output, status, code, now=now, t0=t0))

    def _chart_read(self, payload: dict[str, Any], now: datetime, t0: float) -> dict[str, Any]:
        event = self._record("chart_read", {}, self._chart_view(now), "success", None, now=now, t0=t0)
        return _response(event)

    def _question_asked(self, payload: dict[str, Any], now: datetime, t0: float) -> dict[str, Any]:
        question = payload.get("question")
        if not isinstance(question, str) or not question.strip():
            event = self._record("question_asked", payload, {}, "failed", "INVALID_INPUT", now=now, t0=t0)
            return _response(event)
        reply, topic = self.case.fallback_reply, None
        for line in self.case.patient_script:
            if line.pattern.search(question):
                reply, topic = line.reply, line.topic
                break
        output = {"reply": reply, "topic": topic}
        event = self._record("question_asked", {"question": question}, output, "success", None, now=now, t0=t0)
        return _response(event)

    def _catalog_search(self, payload: dict[str, Any], now: datetime, t0: float) -> dict[str, Any]:
        kind, query = payload.get("kind"), payload.get("query", "")
        if kind not in CATALOG_KINDS or not isinstance(query, str):
            event = self._record("catalog_search", payload, {}, "failed", "INVALID_INPUT", now=now, t0=t0)
            return _response(event)
        output = {"kind": kind, "query": query, "items": self.case.catalog_search(kind, query)}
        event = self._record("catalog_search", {"kind": kind, "query": query}, output, "success", None, now=now, t0=t0)
        return _response(event)

    def _tests_ordered(self, payload: dict[str, Any], now: datetime, t0: float) -> dict[str, Any]:
        names = payload.get("names")
        if not isinstance(names, list) or not all(isinstance(name, str) and name.strip() for name in names):
            event = self._record("tests_ordered", payload, {}, "failed", "INVALID_INPUT", now=now, t0=t0)
            return _response(event)
        existing = {item["name"] for item in self._chart["tests"]}
        catalog_names = {item.name for item in self.case.catalog.get("tests", ())}
        accepted: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []
        for index, name in enumerate(names):
            if name in existing:
                rejected.append({"index": index, "reason": "already ordered"})
            elif name not in catalog_names:
                rejected.append({"index": index, "reason": "unknown test"})
            else:
                existing.add(name)
                self._chart["tests"].append({"name": name, "status": "pending", "result": None})
                self._ordered_at[name] = self._elapsed(now)
                accepted.append({"index": index, "name": name})
        output = {"accepted": accepted, "rejected": rejected}
        return self._finish("tests_ordered", payload, output, len(accepted), len(rejected), now, t0)

    def _results_read(self, payload: dict[str, Any], now: datetime, t0: float) -> dict[str, Any]:
        elapsed = self._elapsed(now)
        results: list[dict[str, Any]] = []
        pending: list[str] = []
        for item in self._chart["tests"]:
            if item["status"] == "pending":
                outcome = self.case.results[item["name"]]
                ready_at = self._ordered_at.get(item["name"], 0.0) + outcome.delay_ms / 1000.0
                if elapsed >= ready_at:
                    item["status"] = "resulted"
                    item["result"] = outcome.text
            if item["status"] == "resulted":
                results.append({"name": item["name"], "result": item["result"]})
            else:
                pending.append(item["name"])
        output = {"status": "pending" if pending else "ready", "results": results, "pending": pending}
        event = self._record("results_read", {}, output, "success", None, now=now, t0=t0)
        return _response(event)

    def _diagnosis_saved(self, payload: dict[str, Any], now: datetime, t0: float) -> dict[str, Any]:
        items = payload.get("items")
        known = {item.name for item in self.case.catalog.get("diagnoses", ())}
        valid = isinstance(items, list) and all(
            isinstance(item, dict)
            and isinstance(item.get("name"), str)
            and item["name"] in known
            and item.get("certainty") in CERTAINTY_VALUES
            for item in items
        )
        if not valid:
            event = self._record("diagnosis_saved", payload, {}, "failed", "INVALID_DIAGNOSIS", now=now, t0=t0)
            return _response(event)
        normalized = [{"name": item["name"], "certainty": item["certainty"]} for item in items]
        self._chart["diagnosis"] = normalized
        output = {"diagnosis": copy.deepcopy(normalized)}
        event = self._record("diagnosis_saved", payload, output, "success", None, now=now, t0=t0)
        return _response(event)

    def _prescriptions_issued(self, payload: dict[str, Any], now: datetime, t0: float) -> dict[str, Any]:
        rows = payload.get("rows")
        if not isinstance(rows, list):
            event = self._record("prescriptions_issued", payload, {}, "failed", "INVALID_INPUT", now=now, t0=t0)
            return _response(event)
        medications: dict[str, CatalogItem] = {item.name: item for item in self.case.catalog.get("medications", ())}
        accepted: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []
        for index, row in enumerate(rows):
            reason = self._prescription_problem(row, medications)
            if reason is not None:
                rejected.append({"index": index, "reason": reason})
                continue
            assert isinstance(row, dict)
            archived = self._archive_prescription(row, medications[row["medication"]])
            self._chart["prescriptions"].append(archived)
            accepted.append({"index": index, "row": copy.deepcopy(archived)})
        output = {"accepted": accepted, "rejected": rejected}
        return self._finish("prescriptions_issued", payload, output, len(accepted), len(rejected), now, t0)

    @staticmethod
    def _prescription_problem(row: Any, medications: dict[str, CatalogItem]) -> str | None:
        if not isinstance(row, dict):
            return "row must be an object"
        medication = row.get("medication")
        if not isinstance(medication, str) or medication not in medications:
            return "unknown medication"
        dose = _as_number(row.get("dose"))
        if dose is None or dose <= 0:
            return "invalid dose"
        days = row.get("days")
        if isinstance(days, bool) or not isinstance(days, int) or days <= 0:
            return "invalid days"
        frequency = row.get("frequency", "每日1次")
        if not isinstance(frequency, str) or not frequency.strip():
            return "invalid frequency"
        route = row.get("route", "口服")
        if not isinstance(route, str) or not route.strip():
            return "invalid route"
        return None

    @staticmethod
    def _archive_prescription(row: dict[str, Any], item: CatalogItem) -> dict[str, Any]:
        frequency = row.get("frequency", "每日1次")
        dose = _as_number(row.get("dose")) or 0.0
        units = dose * doses_per_day(frequency) * row["days"] * float(item.extra.get("unitsPerDose", 1.0))
        pack = float(item.extra.get("packSize", 1.0))
        quantity = max(1, math.ceil(units / pack - 1e-9))
        return {
            "medication": row["medication"],
            "route": row.get("route", "口服"),
            "dose": row.get("dose"),
            "doseUnit": item.extra.get("doseUnit", ""),
            "frequency": frequency,
            "days": row["days"],
            "quantity": quantity,
            "quantityUnit": item.extra.get("quantityUnit", ""),
        }

    def _treatments_issued(self, payload: dict[str, Any], now: datetime, t0: float) -> dict[str, Any]:
        items = payload.get("items")
        if not isinstance(items, list):
            event = self._record("treatments_issued", payload, {}, "failed", "INVALID_INPUT", now=now, t0=t0)
            return _response(event)
        known = {item.name for item in self.case.catalog.get("treatments", ())}
        accepted: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []
        for index, item in enumerate(items):
            reason = self._treatment_problem(item, known)
            if reason is not None:
                rejected.append({"index": index, "reason": reason})
                continue
            assert isinstance(item, dict)
            archived = {"name": item["name"], "frequency": item["frequency"], "total": item["total"]}
            self._chart["treatments"].append(archived)
            accepted.append({"index": index, "row": copy.deepcopy(archived)})
        output = {"accepted": accepted, "rejected": rejected}
        return self._finish("treatments_issued", payload, output, len(accepted), len(rejected), now, t0)

    @staticmethod
    def _treatment_problem(item: Any, known: set[str]) -> str | None:
        if not isinstance(item, dict):
            return "item must be an object"
        name = item.get("name")
        if not isinstance(name, str) or name not in known:
            return "unknown treatment"
        frequency = item.get("frequency")
        if not isinstance(frequency, str) or not frequency.strip():
            return "invalid frequency"
        total = item.get("total")
        if isinstance(total, bool) or not is_number(total) or total < 0:
            return "invalid total"
        return None

    def _instructions_saved(self, payload: dict[str, Any], now: datetime, t0: float) -> dict[str, Any]:
        instructions = payload.get("instructions")
        if not isinstance(instructions, str):
            event = self._record("instructions_saved", payload, {}, "failed", "INVALID_INPUT", now=now, t0=t0)
            return _response(event)
        self._chart["instructions"] = instructions
        output = {"instructions": instructions}
        event = self._record("instructions_saved", payload, output, "success", None, now=now, t0=t0)
        return _response(event)

    def _submit(self, now: datetime, t0: float) -> dict[str, Any]:
        remaining, exhausted = self._budget(now)
        snapshot = self._chart_view(now)
        self._record("chart_snapshot", {}, snapshot, "success", None, now=now, t0=t0)
        output = {"timeBudgetExhausted": exhausted, "remainingSeconds": remaining}
        submitted = self._record("case_submitted", {}, output, "success", None, now=now, t0=t0)
        self._record(
            "run_completed",
            {},
            {"caseId": self.case.case_id, "submitted": True},
            "success",
            None,
            now=now,
            t0=t0,
            case_id=None,
        )
        self._submitted = True
        return _response(submitted)

    _HANDLERS = {
        "chart_read": _chart_read,
        "question_asked": _question_asked,
        "catalog_search": _catalog_search,
        "tests_ordered": _tests_ordered,
        "results_read": _results_read,
        "diagnosis_saved": _diagnosis_saved,
        "prescriptions_issued": _prescriptions_issued,
        "treatments_issued": _treatments_issued,
        "instructions_saved": _instructions_saved,
    }
