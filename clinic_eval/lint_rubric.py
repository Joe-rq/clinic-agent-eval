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
import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

from . import PROG
from .casefile import CaseSpec, load_case
from .common import emit_json, load_jsonl, parse_json
from .privacy import safe_mask
from .rubric import Condition, ConditionGroup, Rubric, canonical_document, load_rubric, parse_rubric
from .schema import case_id, is_submission
from .score import DEFAULT_ACTION_STATUSES, is_authoritative, json_contains, output_lock, score_events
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


def _constraints_consistent(constraints: list[Condition]) -> bool:
    """False when the ANDed constraints are definitely unsatisfiable."""
    for leaf in constraints:
        # Every case that can be graded has a successful chart_snapshot event
        # with empty input and a snapshot output; forbidding all of them makes
        # the criterion unsatisfiable in every scorable run.
        if leaf.kind == "action_absent" and leaf.target == "chart_snapshot" and "success" in _statuses(leaf.params):
            input_pattern = leaf.params.get("input")
            output_pattern = leaf.params.get("output")
            if input_pattern in (None, {}) and output_pattern in (None, {}):
                return False
    equals: dict[str, set[str]] = {}
    contains: dict[str, list[str]] = {}
    regexes: dict[str, list[tuple[Any, str]]] = {}
    llm_fields: set[str] = set()
    for leaf in constraints:
        if leaf.kind == "field_equals":
            equals.setdefault(leaf.target, set()).add(leaf.params["value"])
        elif leaf.kind == "field_contains":
            contains.setdefault(leaf.target, []).append(leaf.params["text"])
        elif leaf.kind == "evidence_quote":
            contains.setdefault(leaf.target, []).append(leaf.params["quote"])
        elif leaf.kind == "field_regex":
            if leaf.pattern is not None:
                regexes.setdefault(leaf.target, []).append((leaf.pattern, leaf.params["pattern"]))
        elif leaf.kind == "llm_judge":
            llm_fields.add(leaf.target)
    for target, values in equals.items():
        if len(values) > 1:
            return False
        value = next(iter(values))
        if target in llm_fields and value == "":
            return False
        for needle in contains.get(target, []):
            if needle not in value:
                return False
        for pattern, _ in regexes.get(target, []):
            if pattern.search(value) is None:
                return False
    exists_leaves = [leaf for leaf in constraints if leaf.kind == "action_exists"]
    absent_leaves = [leaf for leaf in constraints if leaf.kind == "action_absent"]
    for exists in exists_leaves:
        for status in _statuses(exists.params):
            blocked = any(
                absent.target == exists.target
                and status in _statuses(absent.params)
                and _pattern_implies(exists.params.get("input"), absent.params.get("input"))
                and _pattern_implies(exists.params.get("output"), absent.params.get("output"))
                for absent in absent_leaves
            )
            if not blocked:
                break
        else:
            return False
    return True


def _and_parts(node: ConditionGroup) -> tuple[list[Condition], list[ConditionGroup]]:
    leaves: list[Condition] = []
    ors: list[ConditionGroup] = []
    stack: list[Condition | ConditionGroup] = [node]
    while stack:
        item = stack.pop()
        if isinstance(item, ConditionGroup):
            if item.op == "and":
                stack.extend(item.items)
            else:
                ors.append(item)
        else:
            leaves.append(item)
    return leaves, ors


_UNKNOWN_MODEL = object()


def _find_model(
    node: Condition | ConditionGroup, inherited: list[Condition], budget: list[int]
) -> list[Condition] | None | object:
    """Find one consistent constraint set, ``None`` when unsatisfiable, or unknown on budget exhaustion."""
    budget[0] -= 1
    if budget[0] <= 0:
        return _UNKNOWN_MODEL
    if isinstance(node, Condition):
        combined = [*inherited, node]
        return combined if _constraints_consistent(combined) else None
    if node.op == "and":
        leaves, ors = _and_parts(node)
        combined = [*inherited, *leaves]
        if not _constraints_consistent(combined):
            return None
        for branch in ors:
            model = _find_model(branch, combined, budget)
            if model is None:
                return None
            if model is _UNKNOWN_MODEL:
                return _UNKNOWN_MODEL
            assert isinstance(model, list)
            combined = model
            if not _constraints_consistent(combined):
                return None
        return combined
    for child in node.items:
        model = _find_model(child, inherited, budget)
        if model is not None:
            return model
    return None


def _criterion_satisfiable(conditions: ConditionGroup) -> bool:
    """Whether the condition tree has at least one satisfiable path (bounded search)."""
    return _find_model(conditions, [], [2000]) is not None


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
    before = json.dumps(
        canonical_document(baseline)["criteria"], ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    after = json.dumps(
        canonical_document(rubric)["criteria"], ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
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
        if not _criterion_satisfiable(criterion.conditions):
            problems.append(
                _problem("contradiction", "criterion conditions cannot be satisfied together", criterion.id)
            )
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


def _commit_frozen(path: Path, document: dict[str, Any], initial_state: tuple[int, int, str]) -> None:
    """Write the frozen rubric atomically after a final identity/digest check right before replace."""
    data = (json.dumps(document, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
    target = path.resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    parent_info = os.stat(target.parent)
    handle = tempfile.NamedTemporaryFile(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp", delete=False)
    temp_path = Path(handle.name)
    cleanup = True
    try:
        with handle:
            handle.write(data)
        try:
            shutil.copymode(target, temp_path)
        except OSError:
            pass
        if path.resolve() != target:
            raise ValueError("rubric file changed while linting; refusing to freeze")
        try:
            current_parent = os.stat(target.parent)
        except OSError:
            raise ValueError("rubric file changed while linting; refusing to freeze") from None
        if (current_parent.st_dev, current_parent.st_ino) != (parent_info.st_dev, parent_info.st_ino):
            raise ValueError("rubric file changed while linting; refusing to freeze")
        if _file_state(target) != initial_state:
            raise ValueError("rubric file changed while linting; refusing to freeze")
        os.replace(temp_path, target)
        cleanup = False
    finally:
        if cleanup:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass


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
            updated = dict(document)
            updated["frozen"] = True
            updated["hash"] = report["hash"]
            parse_rubric(updated, verify_hash=True, require_frozen=True)
            frozen_path = Path(os.path.normpath(os.path.abspath(args.rubric)))
            with output_lock(frozen_path):
                _commit_frozen(args.rubric, updated, initial_state)
            report["frozen"] = True
            report["storedHash"] = report["hash"]
            written = True
        report["written"] = written
    emit_json(report, indent=2)
    return 0 if report["ok"] else 1
