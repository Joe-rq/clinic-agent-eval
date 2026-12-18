"""Lint a rubric: structure, frozen hash, contradictions and reference-run reachability.

``lint-rubric`` reports problems (exit 1) and warnings (exit 0). Problems block
freezing. With ``--freeze`` a clean draft gets ``frozen: true`` and its
content hash written back atomically. With ``--case`` it checks catalog
references; with ``--reference-run`` it checks the trace validates, the case
was submitted, and every criterion is met by the reference run (criteria that
depend on an LLM judge without a deterministic short-circuit are only warned
about, since lint has no judge).
"""

from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
from typing import Any

from . import PROG
from .casefile import CaseSpec, load_case
from .common import dump_json, emit_json, load_jsonl, parse_json
from .privacy import safe_mask
from .rubric import Condition, ConditionGroup, Rubric, canonical_document, load_rubric, parse_rubric
from .schema import case_id, is_submission
from .score import DEFAULT_ACTION_STATUSES, is_authoritative, json_contains, score_events
from .validate import validate

_CATALOG_TARGETS = {
    "tests": ("name", "tests"),
    "diagnosis": ("name", "diagnoses"),
    "prescriptions": ("medication", "medications"),
    "treatments": ("name", "treatments"),
}


def _problem(code: str, message: str, criterion_id: str | None = None) -> dict[str, Any]:
    entry: dict[str, Any] = {"code": code, "message": safe_mask(message)}
    if criterion_id is not None:
        entry["criterionId"] = safe_mask(criterion_id)
    return entry


def _leaves(node: Condition | ConditionGroup) -> list[Condition]:
    found: list[Condition] = []
    stack: list[Condition | ConditionGroup] = [node]
    while stack:
        item = stack.pop()
        if isinstance(item, ConditionGroup):
            stack.extend(reversed(item.items))
        else:
            found.append(item)
    return found


def _and_leaves(group: ConditionGroup) -> list[Condition]:
    """Leaves reachable through ``and`` groups only (an ``or`` branch is a separate path)."""
    found: list[Condition] = []
    stack: list[Condition | ConditionGroup] = [group]
    while stack:
        item = stack.pop()
        if isinstance(item, ConditionGroup):
            if item.op == "and":
                stack.extend(reversed(item.items))
        else:
            found.append(item)
    return found


def _short(value: Any) -> str:
    text = safe_mask(repr(value))
    return text if len(text) <= 60 else text[:60] + "…"


def _statuses(params: dict[str, Any]) -> set[str]:
    raw = params.get("status", list(DEFAULT_ACTION_STATUSES))
    if isinstance(raw, str):
        return {raw}
    return set(raw)


def _pattern_implies(stronger: Any, weaker: Any) -> bool:
    """Every event matching ``stronger`` also matches ``weaker``."""
    if not weaker:
        return True
    if stronger is None:
        return False
    return json_contains(stronger, weaker)


def _implies(exists_params: dict[str, Any], absent_params: dict[str, Any]) -> bool:
    if not _statuses(exists_params) <= _statuses(absent_params):
        return False
    for key in ("input", "output"):
        if not _pattern_implies(exists_params.get(key), absent_params.get(key)):
            return False
    return True


def _check_and_group(group: ConditionGroup, criterion_id: str, problems: list[dict[str, Any]]) -> None:
    leaves = _and_leaves(group)
    equals: dict[str, set[str]] = {}
    contains: list[tuple[str, str, str]] = []
    regexes: list[tuple[str, Any, str]] = []
    for leaf in leaves:
        if leaf.kind == "field_equals":
            equals.setdefault(leaf.target, set()).add(leaf.params["value"])
        elif leaf.kind == "field_contains":
            contains.append((leaf.target, leaf.params["text"], "field_contains"))
        elif leaf.kind == "evidence_quote":
            contains.append((leaf.target, leaf.params["quote"], "evidence_quote"))
        elif leaf.kind == "field_regex":
            regexes.append((leaf.target, leaf.pattern, leaf.params["pattern"]))
    for target, values in equals.items():
        if len(values) > 1:
            shown = ", ".join(_short(value) for value in sorted(values))
            problems.append(
                _problem(
                    "contradiction",
                    f"field_equals requires {target} to equal several different values ({shown})",
                    criterion_id,
                )
            )
            continue
        value = next(iter(values))
        for field_target, needle, kind in contains:
            if field_target == target and needle not in value:
                problems.append(
                    _problem(
                        "contradiction",
                        f"{kind} requires {target} to contain {_short(needle)}, "
                        f"but field_equals fixes it to {_short(value)}",
                        criterion_id,
                    )
                )
        for field_target, pattern, text in regexes:
            if field_target == target and pattern is not None and pattern.search(value) is None:
                problems.append(
                    _problem(
                        "contradiction",
                        f"field_regex {_short(text)} cannot match {target} when it equals {_short(value)}",
                        criterion_id,
                    )
                )
    exists = [leaf for leaf in leaves if leaf.kind == "action_exists"]
    absent = [leaf for leaf in leaves if leaf.kind == "action_absent"]
    for first in exists:
        for second in absent:
            if first.target == second.target and _implies(first.params, second.params):
                problems.append(
                    _problem(
                        "contradiction",
                        f"action_exists and action_absent both match every {first.target} event with these filters",
                        criterion_id,
                    )
                )


def _walk_groups(
    node: Condition | ConditionGroup,
    criterion_id: str,
    problems: list[dict[str, Any]],
    checked: set[int],
) -> None:
    if not isinstance(node, ConditionGroup):
        return
    if node.op == "and" and id(node) not in checked:
        # Flattening covers this ``and`` group and every ``and`` nested inside
        # it; mark them all so a contradiction is reported once, then keep
        # descending to reach ``and`` groups hidden inside ``or`` branches.
        _check_and_group(node, criterion_id, problems)
        stack: list[Condition | ConditionGroup] = [node]
        while stack:
            item = stack.pop()
            if isinstance(item, ConditionGroup) and item.op == "and":
                checked.add(id(item))
                for child in item.items:
                    if isinstance(child, ConditionGroup) and child.op == "and":
                        stack.append(child)
    for child in node.items:
        if isinstance(child, ConditionGroup):
            _walk_groups(child, criterion_id, problems, checked)


def _check_catalog_refs(rubric: Rubric, case: CaseSpec, problems: list[dict[str, Any]]) -> None:
    names = {
        "tests": {item.name for item in case.catalog.get("tests", ())},
        "diagnoses": {item.name for item in case.catalog.get("diagnoses", ())},
        "medications": {item.name for item in case.catalog.get("medications", ())},
        "treatments": {item.name for item in case.catalog.get("treatments", ())},
    }
    for criterion in rubric.criteria:
        for leaf in _leaves(criterion.conditions):
            if leaf.kind != "list_includes":
                continue
            key, kind = _CATALOG_TARGETS[leaf.target]
            match = leaf.params["match"]
            if key not in match:
                continue
            value = match[key]
            if not isinstance(value, str):
                problems.append(
                    _problem(
                        "unknown_catalog_reference",
                        f"list_includes on {leaf.target} matches {key} with a non-string {_short(value)}",
                        criterion.id,
                    )
                )
            elif value not in names[kind]:
                problems.append(
                    _problem(
                        "unknown_catalog_reference",
                        f"list_includes on {leaf.target} names {value!r}, which is not in catalog.{kind}",
                        criterion.id,
                    )
                )


def _check_reference(
    rubric: Rubric,
    events: list[dict[str, Any]],
    problems: list[dict[str, Any]],
    warnings: list[dict[str, Any]],
) -> None:
    errors, _ = validate(events)
    if errors:
        suffix = f" (+{len(errors) - 1} more)" if len(errors) > 1 else ""
        problems.append(_problem("reference_invalid", f"reference run fails trace validation: {errors[0]}{suffix}"))
    authoritative = [event for event in events if isinstance(event, dict) and is_authoritative(event)]
    case_events = [event for event in authoritative if case_id(event) == rubric.case_id]
    if not any(is_submission(event) for event in case_events):
        problems.append(
            _problem(
                "reference_not_submitted", f"reference run has no successful submission for case {rubric.case_id!r}"
            )
        )
    if errors:
        # A structurally invalid trace is not scored: the validation finding is
        # the report, not a crash or a tool error from the scorer's preconditions.
        return
    if rubric.frozen and not rubric.verified:
        # A hash mismatch is already reported; scoring an unverified frozen
        # rubric would turn the lint report into a tool error.
        return
    try:
        result = score_events(rubric, events, require_frozen=False)
    except (ValueError, TypeError, RecursionError) as error:
        problems.append(_problem("reference_unscorable", f"reference run could not be scored: {error}"))
        return
    if result["status"] == "ungraded":
        if result["reason"] in ("missing_snapshot", "invalid_snapshot"):
            problems.append(_problem("reference_ungraded", f"reference run is ungraded ({result['reason']})"))
            return
        for entry in result["criteria"]:
            if entry["met"] is False:
                problems.append(
                    _problem(
                        "reference_unmet",
                        f"reference run does not meet criterion {entry['id']!r}",
                        entry["id"],
                    )
                )
            elif entry["met"] is None:
                if entry.get("possible") is False:
                    problems.append(
                        _problem(
                            "reference_judge_blocked",
                            f"criterion {entry['id']!r} has a judge condition that can never be satisfied "
                            "(its target text is too long), so reachability cannot be proven",
                            entry["id"],
                        )
                    )
                else:
                    warnings.append(
                        _problem(
                            "reference_judge_unverified",
                            f"criterion {entry['id']!r} depends on an LLM judge; reachability was not proven by lint",
                            entry["id"],
                        )
                    )
        return
    for entry in result["criteria"]:
        if entry["met"] is not True:
            problems.append(
                _problem(
                    "reference_unmet",
                    f"reference run does not meet criterion {entry['id']!r}",
                    entry["id"],
                )
            )


def _check_history(rubric: Rubric, baseline: Rubric, problems: list[dict[str, Any]]) -> None:
    """Check a frozen rubric against its previous frozen version."""
    if baseline.rubric_id != rubric.rubric_id:
        problems.append(
            _problem(
                "baseline_mismatch",
                f"baseline rubricId {baseline.rubric_id!r} does not match rubricId {rubric.rubric_id!r}",
            )
        )
        return
    if baseline.case_id != rubric.case_id:
        problems.append(
            _problem("rubric_history_mismatch", "the same rubricId cannot change its caseId; use a new rubricId")
        )
        return
    before = canonical_document(baseline)["criteria"]
    after = canonical_document(rubric)["criteria"]
    if after == before:
        if rubric.version != baseline.version:
            problems.append(
                _problem(
                    "version_changed_without_edit",
                    f"criteria did not change; version must stay {baseline.version}",
                )
            )
    elif rubric.version != baseline.version + 1:
        problems.append(
            _problem(
                "version_not_incremented",
                f"criteria changed; version must be {baseline.version + 1} after baseline version {baseline.version}",
            )
        )


def lint_document(
    document: Any,
    *,
    case: CaseSpec | None = None,
    reference_events: list[dict[str, Any]] | None = None,
    baseline: Rubric | None = None,
) -> dict[str, Any]:
    """Lint a rubric document (as loaded from JSON) and return the report."""
    problems: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    report: dict[str, Any] = {
        "ok": False,
        "rubricId": None,
        "caseId": None,
        "version": None,
        "hash": None,
        "storedHash": None,
        "frozen": False,
        "criteriaCount": 0,
        "problems": problems,
        "warnings": warnings,
    }
    try:
        rubric = parse_rubric(document, verify_hash=False)
    except (ValueError, RecursionError) as error:
        problems.append(_problem("invalid_rubric", str(error)))
        return report
    raw_hash = document.get("hash") if isinstance(document, dict) else None
    report.update(
        rubricId=safe_mask(rubric.rubric_id),
        caseId=safe_mask(rubric.case_id),
        version=rubric.version,
        hash=rubric.hash,
        storedHash=raw_hash if isinstance(raw_hash, str) else None,
        frozen=rubric.frozen,
        criteriaCount=len(rubric.criteria),
    )
    if isinstance(raw_hash, str) and raw_hash != rubric.hash:
        problems.append(
            _problem(
                "hash_mismatch",
                "stored hash does not match the rubric content; a frozen rubric was edited or the hash is stale",
            )
        )
    for criterion in rubric.criteria:
        _walk_groups(criterion.conditions, criterion.id, problems, set())
    if case is not None:
        if rubric.case_id != case.case_id:
            problems.append(
                _problem("case_mismatch", f"rubric caseId {rubric.case_id!r} does not match case {case.case_id!r}")
            )
        if case.rubric_ref is not None and case.rubric_ref != rubric.rubric_id:
            problems.append(
                _problem(
                    "case_reference_mismatch",
                    f"case rubricRef {case.rubric_ref!r} does not match rubricId {rubric.rubric_id!r}",
                )
            )
        _check_catalog_refs(rubric, case, problems)
    if baseline is not None:
        _check_history(rubric, baseline, problems)
    if reference_events is not None:
        _check_reference(rubric, reference_events, problems, warnings)
    report["ok"] = not problems
    return report


def _read_stable(path: Path) -> tuple[Any, tuple[int, int, str]]:
    """Read and parse the rubric file once, returning (document, identity + content digest)."""
    with path.open("rb") as handle:
        info = os.fstat(handle.fileno())
        raw = handle.read()
    try:
        document = parse_json(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError, RecursionError) as error:
        raise ValueError(f"invalid JSON in {path}: {error}") from error
    return document, (info.st_dev, info.st_ino, hashlib.sha256(raw).hexdigest())


def _file_state(path: Path) -> tuple[int, int, str] | None:
    try:
        with path.open("rb") as handle:
            info = os.fstat(handle.fileno())
            raw = handle.read()
    except OSError:
        return None
    return (info.st_dev, info.st_ino, hashlib.sha256(raw).hexdigest())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog=f"{PROG} lint-rubric", description="Lint a rubric and optionally freeze it")
    parser.add_argument("rubric", type=Path)
    parser.add_argument("--case", type=Path, help="CaseSpec JSON to check ids and catalog references against")
    parser.add_argument("--reference-run", type=Path, help="Trace JSONL that must satisfy every criterion")
    parser.add_argument("--baseline", type=Path, help="Previous frozen rubric JSON to check version/history against")
    parser.add_argument("--freeze", action="store_true", help="Record frozen: true and the content hash when clean")
    args = parser.parse_args(argv)
    document, initial_state = _read_stable(args.rubric)
    case = load_case(args.case) if args.case is not None else None
    events = load_jsonl(args.reference_run) if args.reference_run is not None else None
    baseline = load_rubric(args.baseline, verify_hash=True, require_frozen=True) if args.baseline is not None else None
    report = lint_document(document, case=case, reference_events=events, baseline=baseline)
    if args.freeze:
        written = False
        if report["ok"] and not report["frozen"] and isinstance(document, dict):
            if _file_state(args.rubric) != initial_state:
                raise ValueError("rubric file changed while linting; refusing to freeze")
            updated = dict(document)
            updated["frozen"] = True
            updated["hash"] = report["hash"]
            parse_rubric(updated, verify_hash=True, require_frozen=True)
            dump_json(args.rubric, updated)
            report["frozen"] = True
            report["storedHash"] = report["hash"]
            written = True
        report["written"] = written
    emit_json(report, indent=2)
    return 0 if report["ok"] else 1
