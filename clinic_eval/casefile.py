"""CaseSpec: the synthetic case a mock clinic session is built from.

A case is a JSON document: the starting chart, a small catalog the agent can
search and order from, a scripted patient, and the results the clinic
releases after a test is ordered. Nothing in it names a real patient.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from .common import is_number, load_json
from .privacy import private_content
from .schema import CHART_TEXT_FIELDS

CATALOG_KINDS = ("tests", "diagnoses", "medications", "treatments")
INITIAL_CHART_FIELDS = tuple(field for field in CHART_TEXT_FIELDS if field != "instructions")
CASE_KEYS = {
    "caseId",
    "title",
    "presentation",
    "initialChart",
    "catalog",
    "patientScript",
    "results",
    "fallbackReply",
    "timeBudgetSeconds",
    "rubricRef",
    "referenceRun",
}
DEFAULT_FALLBACK_REPLY = "我不太清楚。"
DEFAULT_BUDGET_SECONDS = 600.0
_FREQUENCY = re.compile(r"每日\s*(\d+)\s*次")
_CATALOG_KEYS = {
    "tests": {"name", "synonyms", "category"},
    "diagnoses": {"name", "synonyms", "category"},
    "treatments": {"name", "synonyms", "category"},
    "medications": {"name", "synonyms", "category", "doseUnit", "quantityUnit", "packSize", "unitsPerDose"},
}
_SCRIPT_KEYS = {"match", "reply", "topic"}
_RESULT_KEYS = {"text", "delayMs"}
MAX_DOSES_PER_DAY = 48
MAX_BUDGET_SECONDS = 86400


@dataclass(frozen=True)
class PatientLine:
    """One scripted reply: the first line whose pattern matches the question answers it."""

    pattern: re.Pattern[str]
    reply: str
    topic: str | None


@dataclass(frozen=True)
class CatalogItem:
    """One entry of the catalog; medications also carry what the clinic derives from them."""

    name: str
    synonyms: tuple[str, ...]
    category: str
    extra: dict[str, Any]


@dataclass(frozen=True)
class TestResult:
    """What the clinic returns for a test, and how long after ordering."""

    text: str
    delay_ms: float
    delay_us: int


@dataclass(frozen=True)
class CaseSpec:
    """A validated synthetic case."""

    case_id: str
    title: str
    presentation: str
    initial_chart: dict[str, str]
    catalog: dict[str, tuple[CatalogItem, ...]]
    patient_script: tuple[PatientLine, ...]
    results: dict[str, TestResult]
    fallback_reply: str = DEFAULT_FALLBACK_REPLY
    time_budget_seconds: float = DEFAULT_BUDGET_SECONDS
    rubric_ref: str | None = None
    reference_run: str | None = None

    def catalog_search(self, kind: str, query: str) -> list[dict[str, Any]]:
        """Catalog entries of ``kind`` whose name or synonym contains ``query`` (case-insensitive)."""
        needle = query.strip().lower()
        found: list[dict[str, Any]] = []
        for item in self.catalog.get(kind, ()):
            haystacks = (item.name.lower(), *(synonym.lower() for synonym in item.synonyms))
            if needle and not any(needle in text for text in haystacks):
                continue
            entry: dict[str, Any] = {"name": item.name, "category": item.category, "synonyms": list(item.synonyms)}
            if kind == "medications":
                entry["doseUnit"] = item.extra.get("doseUnit", "")
                entry["quantityUnit"] = item.extra.get("quantityUnit", "")
            found.append(entry)
        return found

    def item(self, kind: str, name: str) -> CatalogItem | None:
        for item in self.catalog.get(kind, ()):
            if item.name == name:
                return item
        return None


def doses_per_day(frequency: str) -> int | None:
    """How many doses a day a frequency phrase asks for.

    Plain text counts as once; a number outside 1..MAX_DOSES_PER_DAY (or one too
    long to read) is invalid and returns None.
    """
    match = _FREQUENCY.search(frequency)
    if match is None:
        return 1
    digits = match.group(1)
    if len(digits) > 3:
        return None
    value = int(digits)
    return value if 1 <= value <= MAX_DOSES_PER_DAY else None


def _check_private(document: Any) -> None:
    """Reject a CaseSpec whose text holds anything the privacy rules forbid."""
    stack: list[tuple[Any, str]] = [(document, "case")]
    while stack:
        item, where = stack.pop()
        if isinstance(item, str):
            kinds = private_content(item)
            if kinds:
                raise ValueError(f"{where}: contains {kinds[0]}")
        elif isinstance(item, (int, float)) and not isinstance(item, bool):
            # Trace validation also scans numbers written as text.
            kinds = private_content(str(item))
            if kinds:
                raise ValueError(f"{where}: contains {kinds[0]}")
        elif isinstance(item, dict):
            for key, value in item.items():
                if isinstance(key, str):
                    kinds = private_content(key)
                    if kinds:
                        raise ValueError(f"{where}: a key contains {kinds[0]}")
                stack.append((value, f"{where}.{key}" if isinstance(key, str) else where))
        elif isinstance(item, list):
            for index, value in enumerate(item):
                stack.append((value, f"{where}[{index}]"))


def _fail(where: str, message: str) -> ValueError:
    return ValueError(f"{where}: {message}")


def _text(value: Any, where: str, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        raise _fail(where, "must be a non-empty string" if not allow_empty else "must be a string")
    return value


def _string_list(value: Any, where: str) -> list[str]:
    if not isinstance(value, list):
        raise _fail(where, "must be a list")
    for position, item in enumerate(value):
        if not isinstance(item, str) or not item.strip():
            raise _fail(f"{where}[{position}]", "must be a non-empty string")
    return value


def _positive_number(value: Any, where: str) -> int | float:
    """A positive number, kept as written (an int stays an exact int)."""
    if not is_number(value) or value <= 0:
        raise _fail(where, "must be a positive number")
    return value


def _parse_initial_chart(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        raise _fail("initialChart", "must be an object")
    chart: dict[str, str] = {}
    for key, text in value.items():
        if key not in INITIAL_CHART_FIELDS:
            raise _fail("initialChart", f"unknown field {key!r}")
        chart[key] = _text(text, f"initialChart.{key}", allow_empty=True)
    return chart


def _parse_catalog(value: Any) -> dict[str, tuple[CatalogItem, ...]]:
    if not isinstance(value, dict):
        raise _fail("catalog", "must be an object")
    for key in value:
        if key not in CATALOG_KINDS:
            raise _fail("catalog", f"unknown kind {key!r}")
    catalog: dict[str, tuple[CatalogItem, ...]] = {}
    for kind in CATALOG_KINDS:
        entries = value.get(kind, [])
        if not isinstance(entries, list):
            raise _fail(f"catalog.{kind}", "must be a list")
        seen: set[str] = set()
        items: list[CatalogItem] = []
        for position, entry in enumerate(entries):
            where = f"catalog.{kind}[{position}]"
            if not isinstance(entry, dict):
                raise _fail(where, "must be an object")
            unknown = sorted(set(entry) - _CATALOG_KEYS[kind])
            if unknown:
                raise _fail(where, f"unknown fields {unknown}")
            name = _text(entry.get("name"), f"{where}.name")
            if name in seen:
                raise _fail(f"{where}.name", "is repeated in this catalog kind")
            seen.add(name)
            synonyms = tuple(_string_list(entry.get("synonyms", []), f"{where}.synonyms"))
            category = entry.get("category", "")
            if not isinstance(category, str):
                raise _fail(f"{where}.category", "must be a string")
            extra: dict[str, Any] = {}
            if kind == "medications":
                for key in ("doseUnit", "quantityUnit"):
                    unit = entry.get(key, "")
                    if not isinstance(unit, str):
                        raise _fail(f"{where}.{key}", "must be a string")
                    extra[key] = unit
                extra["packSize"] = _positive_number(entry.get("packSize", 1), f"{where}.packSize")
                extra["unitsPerDose"] = _positive_number(entry.get("unitsPerDose", 1), f"{where}.unitsPerDose")
            items.append(CatalogItem(name=name, synonyms=synonyms, category=category, extra=extra))
        catalog[kind] = tuple(items)
    return catalog


def _parse_script(value: Any) -> tuple[PatientLine, ...]:
    if not isinstance(value, list):
        raise _fail("patientScript", "must be a list")
    lines: list[PatientLine] = []
    for position, entry in enumerate(value):
        where = f"patientScript[{position}]"
        if not isinstance(entry, dict):
            raise _fail(where, "must be an object")
        unknown = sorted(set(entry) - _SCRIPT_KEYS)
        if unknown:
            raise _fail(where, f"unknown fields {unknown}")
        if "reply" not in entry:
            raise _fail(where, "reply is required")
        expression = _text(entry.get("match"), f"{where}.match")
        try:
            pattern = re.compile(expression, re.IGNORECASE)
        except (re.error, OverflowError):
            raise ValueError(f"{where}.match is not a valid regex") from None
        reply = entry.get("reply", "")
        if not isinstance(reply, str):
            raise _fail(f"{where}.reply", "must be a string")
        topic = entry.get("topic")
        if topic is not None and not isinstance(topic, str):
            raise _fail(f"{where}.topic", "must be a string or null")
        lines.append(PatientLine(pattern=pattern, reply=reply, topic=topic))
    return tuple(lines)


def _parse_results(value: Any, catalog: dict[str, tuple[CatalogItem, ...]]) -> dict[str, TestResult]:
    if not isinstance(value, dict):
        raise _fail("results", "must be an object")
    known = {item.name for item in catalog.get("tests", ())}
    parsed: dict[str, TestResult] = {}
    for name, entry in value.items():
        where = f"results[{name!r}]"
        if name not in known:
            raise _fail(where, "names a test that is not in the catalog")
        if not isinstance(entry, dict):
            raise _fail(where, "must be an object")
        unknown = sorted(set(entry) - _RESULT_KEYS)
        if unknown:
            raise _fail(where, f"unknown fields {unknown}")
        if "text" not in entry:
            raise _fail(where, "text is required")
        text = entry.get("text")
        if not isinstance(text, str):
            raise _fail(f"{where}.text", "must be a string")
        delay = entry.get("delayMs", 0)
        if not is_number(delay) or delay < 0:
            raise _fail(f"{where}.delayMs", "must be a nonnegative number")
        delay_us = math.ceil(Decimal(str(delay)) * 1000)
        parsed[name] = TestResult(text=text, delay_ms=float(delay), delay_us=delay_us)
    missing = sorted(known - parsed.keys())
    if missing:
        raise _fail("results", f"missing results for tests {missing}")
    return parsed


def parse_case(document: Any) -> CaseSpec:
    """Validate a CaseSpec document (as loaded from JSON) and build the case."""
    if not isinstance(document, dict):
        raise _fail("case", "must be an object")
    _check_private(document)
    unknown = sorted(set(document) - CASE_KEYS)
    if unknown:
        raise _fail("case", f"unknown keys {unknown}")
    case_id = _text(document.get("caseId"), "caseId")
    title = _text(document.get("title", ""), "title", allow_empty=True)
    presentation = _text(document.get("presentation", ""), "presentation", allow_empty=True)
    initial_chart = _parse_initial_chart(document.get("initialChart", {}))
    if "chiefComplaint" not in initial_chart and presentation.strip():
        initial_chart["chiefComplaint"] = presentation
    catalog = _parse_catalog(document.get("catalog", {}))
    script = _parse_script(document.get("patientScript", []))
    results = _parse_results(document.get("results", {}), catalog)
    fallback = document.get("fallbackReply", DEFAULT_FALLBACK_REPLY)
    if not isinstance(fallback, str):
        raise _fail("fallbackReply", "must be a string")
    budget = document.get("timeBudgetSeconds", DEFAULT_BUDGET_SECONDS)
    if not is_number(budget) or budget <= 0 or budget > MAX_BUDGET_SECONDS:
        raise _fail("timeBudgetSeconds", f"must be a positive number up to {MAX_BUDGET_SECONDS}")
    optional: dict[str, str | None] = {}
    for key in ("rubricRef", "referenceRun"):
        value = document.get(key)
        if value is not None and not isinstance(value, str):
            raise _fail(key, "must be a string or null")
        optional[key] = value
    return CaseSpec(
        case_id=case_id,
        title=title,
        presentation=presentation,
        initial_chart=initial_chart,
        catalog=catalog,
        patient_script=script,
        results=results,
        fallback_reply=fallback,
        time_budget_seconds=float(budget),
        rubric_ref=optional["rubricRef"],
        reference_run=optional["referenceRun"],
    )


def load_case(path: Path | str) -> CaseSpec:
    """Load a CaseSpec JSON file."""
    return parse_case(load_json(path))
