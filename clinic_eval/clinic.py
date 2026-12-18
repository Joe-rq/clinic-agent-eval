"""The mock clinic session engine: one case, one chart, one server-written trace.

Every call an agent makes goes through ``Session.invoke``. The engine applies
it to the chart, writes the authoritative trace event, and answers. The
``chart_snapshot`` event is written by the engine at submission, never by the
agent: grading reads the chart the clinic archived, not the agent's account.
"""

from __future__ import annotations

import copy
import json
import os
import re
import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from decimal import ROUND_CEILING, Decimal
from pathlib import Path
from typing import Any

from .casefile import CATALOG_KINDS, CaseSpec, CatalogItem, doses_per_day
from .common import MAX_DEPTH, is_number, nesting_depth, write_text
from .privacy import privacy_problems, private_content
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
_PRESCRIPTION_KEYS = ("medication", "route", "dose", "frequency", "days")
_TREATMENT_KEYS = ("name", "frequency", "total")
MAX_EVENTS = 2000
MAX_QUESTION_CHARS = 1000
MAX_PAYLOAD_DEPTH = MAX_DEPTH - 8
MAX_DOSE = 1_000_000.0
MAX_DAYS = 3650
MAX_QUANTITY = 1_000_000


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
    return number if is_number(number) else None


def _scalar(value: Any) -> Any:
    """A JSON scalar kept as it is; containers become None in recorded inputs."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return None


def _restrict(row: Any, keys: tuple[str, ...]) -> Any:
    """The contract fields of one input row, for the trace: no extra keys ride along."""
    if not isinstance(row, dict):
        return _scalar(row)
    return {key: _scalar(row[key]) for key in keys if key in row}


def _response(event: dict[str, Any]) -> dict[str, Any]:
    return {"status": event["status"], "errorCode": event["errorCode"], "output": copy.deepcopy(event["output"])}


def _status_for(accepted: int, rejected: int) -> tuple[str, str | None]:
    if accepted and not rejected:
        return "success", None
    if accepted:
        return "partial", None
    return "failed", "ALL_REJECTED"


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
        start: bool = True,
    ) -> None:
        if not isinstance(run_id, str) or not run_id.strip():
            raise ValueError("runId must be a non-empty string")
        if private_content(run_id):
            raise ValueError("runId contains private content")
        budget = case.time_budget_seconds if budget_seconds is None else budget_seconds
        if not is_number(budget) or budget <= 0:
            raise ValueError("time budget must be a positive number")
        self.case = case
        self.run_id = run_id
        self.budget = float(budget)
        self._clock = clock or _utc_now
        self._trace_path: Path | None = None
        if trace_path is not None:
            # ``missing/../x`` names x: normalize before the existence check.
            self._trace_path = Path(os.path.normpath(os.path.abspath(trace_path)))
            if self._trace_path.exists():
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
        self._ordered_at: dict[str, datetime] = {}
        self._started_at: datetime | None = None
        if start:
            self.start()

    def start(self) -> None:
        """Claim the trace file (exclusive create) and record ``run_started``."""
        with self._lock:
            if self._started_at is not None:
                return
            if self._trace_path is not None:
                self._trace_path.parent.mkdir(parents=True, exist_ok=True)
                try:
                    handle = os.open(self._trace_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666)
                except FileExistsError:
                    raise ValueError("trace file already exists") from None
                os.close(handle)
            now = self._tick()
            self._started_at = now
            try:
                self._record(
                    "run_started",
                    {"caseId": self.case.case_id, "timeBudgetSeconds": self.budget},
                    {},
                    "success",
                    None,
                    now=now,
                    t0=time.monotonic(),
                    case_id=None,
                )
            except BaseException:
                self._started_at = None
                if self._trace_path is not None and not self._events:
                    self._trace_path.unlink(missing_ok=True)
                raise

    @property
    def events(self) -> list[dict[str, Any]]:
        """A copy of the events written so far."""
        with self._lock:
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

    def _elapsed_us(self, now: datetime) -> int:
        started = self._started_at or now
        delta = now - started
        return max(0, (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds)

    def _budget(self, now: datetime) -> tuple[float, bool]:
        raw = self.budget - self._elapsed_us(now) / 1_000_000
        remaining = 0.0 if raw <= 0 else round(raw, 3)
        return remaining, raw <= 0 or remaining <= 0

    def _chart_view(self, now: datetime) -> dict[str, Any]:
        view: dict[str, Any] = {field: self._chart[field] for field in CHART_TEXT_FIELDS}
        for field in CHART_LIST_FIELDS:
            view[field] = copy.deepcopy(self._chart[field])
        remaining, exhausted = self._budget(now)
        view["remainingSeconds"] = remaining
        view["timeBudgetExhausted"] = exhausted
        return view

    def _make_event(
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
        return {
            "ts": _format_ts(now),
            "runId": self.run_id,
            "caseId": self.case.case_id if case_id is _DEFAULT_CASE else case_id,
            "actionId": f"a-{self._next_action:04d}",
            "tool": tool,
            "input": copy.deepcopy(input_payload),
            "output": copy.deepcopy(output_payload),
            "durationMs": round(max(0.0, (time.monotonic() - t0) * 1000), 3),
            "status": status,
            "errorCode": error_code,
        }

    def _append_events(self, new_events: list[dict[str, Any]]) -> None:
        """Write the new events to disk first, then publish them in memory."""
        candidate = self._events + new_events
        if self._trace_path is not None:
            write_text(
                self._trace_path,
                "".join(json.dumps(item, ensure_ascii=False, allow_nan=False) + "\n" for item in candidate),
            )
        self._events = candidate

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
        event = self._make_event(
            tool, input_payload, output_payload, status, error_code, now=now, t0=t0, case_id=case_id
        )
        self._append_events([event])
        return event

    def invoke(self, action: str, payload: Any = None) -> dict[str, Any]:
        """Run one tool call. Returns ``{"status", "errorCode", "output"}``."""
        with self._lock:
            tool = TOOL_ALIASES.get(action) if isinstance(action, str) else None
            if tool is None:
                return {"status": "failed", "errorCode": "UNKNOWN_TOOL", "output": {}}
            if self._started_at is None:
                self.start()
            if len(self._events) >= MAX_EVENTS:
                return {"status": "failed", "errorCode": "SESSION_LIMIT", "output": {}}
            now = self._tick()
            t0 = time.monotonic()
            if self._submitted:
                event = self._record("error", {"tool": tool}, {}, "failed", "CASE_SUBMITTED", now=now, t0=t0)
                return _response(event)
            if not isinstance(payload, dict) or nesting_depth(payload) > MAX_PAYLOAD_DEPTH:
                event = self._record(tool, {}, {}, "failed", "INVALID_PAYLOAD", now=now, t0=t0)
                return _response(event)
            if privacy_problems(payload):
                event = self._record("error", {"tool": tool}, {}, "failed", "PRIVACY_REJECTED", now=now, t0=t0)
                return _response(event)
            try:
                if tool == "case_submitted":
                    return self._submit(now, t0)
                return self._HANDLERS[tool](self, payload, now, t0)
            except OSError:
                return {"status": "failed", "errorCode": "STORAGE_ERROR", "output": {}}

    def _chart_read(self, payload: dict[str, Any], now: datetime, t0: float) -> dict[str, Any]:
        event = self._record("chart_read", {}, self._chart_view(now), "success", None, now=now, t0=t0)
        return _response(event)

    def _question_asked(self, payload: dict[str, Any], now: datetime, t0: float) -> dict[str, Any]:
        question = payload.get("question")
        if not isinstance(question, str) or not question.strip() or len(question) > MAX_QUESTION_CHARS:
            recorded = {"question": question} if isinstance(question, str) and len(question) <= 200 else {}
            event = self._record("question_asked", recorded, {}, "failed", "INVALID_INPUT", now=now, t0=t0)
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
            event = self._record("catalog_search", {}, {}, "failed", "INVALID_INPUT", now=now, t0=t0)
            return _response(event)
        output = {"kind": kind, "query": query, "items": self.case.catalog_search(kind, query)}
        event = self._record("catalog_search", {"kind": kind, "query": query}, output, "success", None, now=now, t0=t0)
        return _response(event)

    def _tests_ordered(self, payload: dict[str, Any], now: datetime, t0: float) -> dict[str, Any]:
        names = payload.get("names")
        if not isinstance(names, list):
            event = self._record("tests_ordered", {}, {}, "failed", "INVALID_INPUT", now=now, t0=t0)
            return _response(event)
        existing = {item["name"] for item in self._chart["tests"]}
        catalog_names = {item.name for item in self.case.catalog.get("tests", ())}
        accepted: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []
        new_tests: list[str] = []
        for index, name in enumerate(names):
            if not isinstance(name, str) or not name.strip():
                rejected.append({"index": index, "reason": "invalid name"})
            elif name in existing:
                rejected.append({"index": index, "reason": "already ordered"})
            elif name not in catalog_names:
                rejected.append({"index": index, "reason": "unknown test"})
            else:
                existing.add(name)
                new_tests.append(name)
                accepted.append({"index": index, "name": name})
        output = {"accepted": accepted, "rejected": rejected}
        status, code = _status_for(len(accepted), len(rejected))
        recorded = {"names": [name if isinstance(name, str) else None for name in names]}
        event = self._record("tests_ordered", recorded, output, status, code, now=now, t0=t0)
        for name in new_tests:
            self._chart["tests"].append({"name": name, "status": "pending", "result": None})
            self._ordered_at[name] = now
        return _response(event)

    def _results_read(self, payload: dict[str, Any], now: datetime, t0: float) -> dict[str, Any]:
        newly_ready: list[dict[str, Any]] = []
        results: list[dict[str, Any]] = []
        pending: list[str] = []
        for item in self._chart["tests"]:
            status = item["status"]
            result = item["result"]
            if status == "pending":
                ordered = self._ordered_at.get(item["name"])
                outcome = self.case.results[item["name"]]
                delay = timedelta(microseconds=round(outcome.delay_ms * 1000))
                if ordered is not None and now - ordered >= delay:
                    status, result = "resulted", outcome.text
                    newly_ready.append({"name": item["name"], "result": result})
            if status == "resulted":
                results.append({"name": item["name"], "result": result})
            else:
                pending.append(item["name"])
        output = {"status": "pending" if pending else "ready", "results": results, "pending": pending}
        event = self._record("results_read", {}, output, "success", None, now=now, t0=t0)
        for ready in newly_ready:
            for item in self._chart["tests"]:
                if item["name"] == ready["name"]:
                    item["status"] = "resulted"
                    item["result"] = ready["result"]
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
            event = self._record("diagnosis_saved", {}, {}, "failed", "INVALID_DIAGNOSIS", now=now, t0=t0)
            return _response(event)
        assert isinstance(items, list)
        normalized = [{"name": item["name"], "certainty": item["certainty"]} for item in items]
        output = {"diagnosis": copy.deepcopy(normalized)}
        event = self._record("diagnosis_saved", {"items": normalized}, output, "success", None, now=now, t0=t0)
        self._chart["diagnosis"] = normalized
        return _response(event)

    def _prescriptions_issued(self, payload: dict[str, Any], now: datetime, t0: float) -> dict[str, Any]:
        rows = payload.get("rows")
        if not isinstance(rows, list):
            event = self._record("prescriptions_issued", {}, {}, "failed", "INVALID_INPUT", now=now, t0=t0)
            return _response(event)
        medications: dict[str, CatalogItem] = {item.name: item for item in self.case.catalog.get("medications", ())}
        accepted: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []
        archived_rows: list[dict[str, Any]] = []
        for index, row in enumerate(rows):
            reason = self._prescription_problem(row, medications)
            if reason is not None:
                rejected.append({"index": index, "reason": reason})
                continue
            assert isinstance(row, dict)
            try:
                archived = self._archive_prescription(row, medications[row["medication"]])
            except (ArithmeticError, ValueError):
                rejected.append({"index": index, "reason": "invalid dose"})
                continue
            if archived["quantity"] > MAX_QUANTITY:
                rejected.append({"index": index, "reason": "quantity too large"})
                continue
            archived_rows.append(archived)
            accepted.append({"index": index, "row": copy.deepcopy(archived)})
        output = {"accepted": accepted, "rejected": rejected}
        status, code = _status_for(len(accepted), len(rejected))
        recorded = {"rows": [_restrict(row, _PRESCRIPTION_KEYS) for row in rows]}
        event = self._record("prescriptions_issued", recorded, output, status, code, now=now, t0=t0)
        self._chart["prescriptions"].extend(archived_rows)
        return _response(event)

    @staticmethod
    def _prescription_problem(row: Any, medications: dict[str, CatalogItem]) -> str | None:
        if not isinstance(row, dict):
            return "row must be an object"
        medication = row.get("medication")
        if not isinstance(medication, str) or medication not in medications:
            return "unknown medication"
        dose = _as_number(row.get("dose"))
        if dose is None or dose <= 0 or dose > MAX_DOSE:
            return "invalid dose"
        days = row.get("days")
        if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= MAX_DAYS:
            return "invalid days"
        frequency = row.get("frequency", "每日1次")
        if not isinstance(frequency, str) or not frequency.strip() or doses_per_day(frequency) is None:
            return "invalid frequency"
        route = row.get("route", "口服")
        if not isinstance(route, str) or not route.strip():
            return "invalid route"
        return None

    @staticmethod
    def _archive_prescription(row: dict[str, Any], item: CatalogItem) -> dict[str, Any]:
        frequency = row.get("frequency", "每日1次")
        doses = doses_per_day(frequency)
        if doses is None:
            raise ValueError("invalid frequency")
        dose_text = str(row["dose"]).strip()
        units = (
            Decimal(dose_text)
            * Decimal(doses)
            * Decimal(row["days"])
            * Decimal(str(item.extra.get("unitsPerDose", 1.0)))
        )
        pack = Decimal(str(item.extra.get("packSize", 1.0)))
        quantity = max(1, int((units / pack).to_integral_value(rounding=ROUND_CEILING)))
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
            event = self._record("treatments_issued", {}, {}, "failed", "INVALID_INPUT", now=now, t0=t0)
            return _response(event)
        known = {item.name for item in self.case.catalog.get("treatments", ())}
        accepted: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []
        archived_items: list[dict[str, Any]] = []
        for index, item in enumerate(items):
            reason = self._treatment_problem(item, known)
            if reason is not None:
                rejected.append({"index": index, "reason": reason})
                continue
            assert isinstance(item, dict)
            archived = {"name": item["name"], "frequency": item["frequency"], "total": item["total"]}
            archived_items.append(archived)
            accepted.append({"index": index, "row": copy.deepcopy(archived)})
        output = {"accepted": accepted, "rejected": rejected}
        status, code = _status_for(len(accepted), len(rejected))
        recorded = {"items": [_restrict(item, _TREATMENT_KEYS) for item in items]}
        event = self._record("treatments_issued", recorded, output, status, code, now=now, t0=t0)
        self._chart["treatments"].extend(archived_items)
        return _response(event)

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
            event = self._record("instructions_saved", {}, {}, "failed", "INVALID_INPUT", now=now, t0=t0)
            return _response(event)
        output = {"instructions": instructions}
        event = self._record(
            "instructions_saved", {"instructions": instructions}, output, "success", None, now=now, t0=t0
        )
        self._chart["instructions"] = instructions
        return _response(event)

    def _submit(self, now: datetime, t0: float) -> dict[str, Any]:
        remaining, exhausted = self._budget(now)
        snapshot = self._chart_view(now)
        snapshot_event = self._make_event("chart_snapshot", {}, snapshot, "success", None, now=now, t0=t0)
        output = {"timeBudgetExhausted": exhausted, "remainingSeconds": remaining}
        submitted = self._make_event("case_submitted", {}, output, "success", None, now=now, t0=t0)
        completed = self._make_event(
            "run_completed",
            {},
            {"caseId": self.case.case_id, "submitted": True},
            "success",
            None,
            now=now,
            t0=t0,
            case_id=None,
        )
        self._append_events([snapshot_event, submitted, completed])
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
