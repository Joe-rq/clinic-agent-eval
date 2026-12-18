"""Score one case against a frozen rubric, reading the snapshot and trace events only.

Final state comes from the case's ``chart_snapshot``; behavior checks come from
the server-written trace events up to submission. A case without a usable
snapshot is ``ungraded`` (scores are ``null``, never zero). The weighted score
is ``metWeight / totalWeight``; a missed critical criterion multiplies it by
0.4 and sets ``passed`` to false. ``passed`` needs a score of at least 0.75
and no missed critical criterion. Thresholds are compared as exact fractions.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shlex
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

from . import PROG
from .common import dump_json, emit_json, ensure_distinct_output, is_number, load_jsonl
from .judge import (
    DEFAULT_TIMEOUT,
    MAX_JUDGE_TEXT,
    Judge,
    JudgeCache,
    JudgeError,
    SubprocessJudge,
    cache_key,
    verify_verdict,
)
from .privacy import mask_text
from .rubric import (
    Condition,
    ConditionGroup,
    Criterion,
    Rubric,
    condition_key,
    content_hash,
    load_rubric,
)
from .schema import case_id, event_type, is_submission, snapshot_of, validate_chart

SCORE_VERSION = 1
PASS_THRESHOLD = Fraction(3, 4)
CRITICAL_MULTIPLIER = Fraction(2, 5)
DEFAULT_ACTION_STATUSES = ("success", "partial")
MAX_EVIDENCE_TEXT = 200
MAX_EVIDENCE_ITEMS = 50
_HEX64 = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)


def _safe_mask(text: str) -> str:
    try:
        return mask_text(text)
    except ValueError:
        return "[MASKED]"


def _clip(value: Any, limit: int = MAX_EVIDENCE_TEXT) -> Any:
    """Mask sensitive patterns, then shorten; strings only, other scalars pass through."""
    if not isinstance(value, str):
        return value
    masked = _safe_mask(value)
    return masked if len(masked) <= limit else masked[:limit] + "…"


def snapshot_hash(snapshot: dict[str, Any]) -> str:
    """The canonical SHA-256 hash of a snapshot object."""
    canonical = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _scalar_equals(actual: Any, expected: Any) -> bool:
    """Equality for JSON scalars: numbers compare numerically, booleans only with booleans."""
    if isinstance(expected, bool) or isinstance(actual, bool):
        return isinstance(expected, bool) and isinstance(actual, bool) and expected is actual
    if expected is None or actual is None:
        return expected is None and actual is None
    if isinstance(expected, (int, float)):
        return isinstance(actual, (int, float)) and actual == expected
    if isinstance(expected, str):
        return isinstance(actual, str) and actual == expected
    return actual == expected


def json_contains(actual: Any, expected: Any) -> bool:
    """True when ``actual`` contains ``expected``: objects by subset, lists by membership.

    Every value in an expected object must exist with a matching value in the
    actual object; every element of an expected list must match some element
    of the actual list. Scalars compare with :func:`_scalar_equals`.
    """
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            return False
        return all(key in actual and json_contains(actual[key], value) for key, value in expected.items())
    if isinstance(expected, list):
        if not isinstance(actual, list):
            return False
        return all(any(json_contains(candidate, item) for candidate in actual) for item in expected)
    return _scalar_equals(actual, expected)


@dataclass(frozen=True)
class _Context:
    rubric: Rubric
    snapshot: dict[str, Any]
    snapshot_hash: str
    events: list[dict[str, Any]]
    judge: Judge | None
    cache: JudgeCache | None


def _eval_judge(
    condition: Condition, base: dict[str, Any], ctx: _Context, criterion: Criterion
) -> tuple[bool | None, dict[str, Any]]:
    text = ctx.snapshot[condition.target]
    if ctx.judge is None:
        return None, {**base, "met": None, "error": "judge_disabled", "judgeVersion": None}
    version = ctx.judge.version
    if len(text) > MAX_JUDGE_TEXT:
        return None, {**base, "met": None, "error": "target text is too long for the judge", "judgeVersion": version}
    request = {
        "kind": "llm_judge",
        "rubric": {"rubricId": ctx.rubric.rubric_id, "version": ctx.rubric.version, "hash": ctx.rubric.hash},
        "criterion": {"id": criterion.id, "title": criterion.title, "category": criterion.category},
        "target": condition.target,
        "text": text,
        "snapshotHash": ctx.snapshot_hash,
        "prompt": condition.params["prompt"],
    }
    key = cache_key(ctx.rubric.hash, ctx.snapshot_hash, version, criterion.id, condition_key(condition))
    cached = False
    try:
        verdict = ctx.cache.get(key, text) if ctx.cache is not None else None
        if verdict is not None:
            cached = True
        else:
            verdict = verify_verdict(ctx.judge.judge(request), text)
            if ctx.cache is not None:
                ctx.cache.put(key, verdict)
    except JudgeError as error:
        return None, {**base, "met": None, "error": _clip(str(error)), "judgeVersion": version}
    return verdict["met"], {
        **base,
        "met": verdict["met"],
        "quote": _clip(verdict["quote"]),
        "judgeVersion": version,
        "cached": cached,
    }


def _eval_leaf(condition: Condition, ctx: _Context, criterion: Criterion) -> tuple[bool | None, dict[str, Any]]:
    base: dict[str, Any] = {"kind": condition.kind, "target": condition.target}
    snapshot = ctx.snapshot
    if condition.kind == "field_equals":
        actual = snapshot[condition.target]
        met = actual == condition.params["value"]
        return met, {**base, "met": met, "expected": condition.params["value"], "actual": _clip(actual)}
    if condition.kind == "field_contains":
        actual = snapshot[condition.target]
        met = condition.params["text"] in actual
        return met, {**base, "met": met, "text": condition.params["text"]}
    if condition.kind == "field_regex":
        actual = snapshot[condition.target]
        assert condition.pattern is not None
        match = condition.pattern.search(actual)
        met = match is not None
        return met, {
            **base,
            "met": met,
            "pattern": condition.params["pattern"],
            "match": _clip(match.group(0)) if match is not None else None,
        }
    if condition.kind == "list_includes":
        match_spec = condition.params["match"]
        found: int | None = None
        for index, item in enumerate(snapshot[condition.target]):
            if isinstance(item, dict) and all(
                key in item and _scalar_equals(item[key], value) for key, value in match_spec.items()
            ):
                found = index
                break
        met = found is not None
        return met, {**base, "met": met, "match": match_spec, "index": found}
    if condition.kind in ("action_exists", "action_absent"):
        statuses = condition.params.get("status", list(DEFAULT_ACTION_STATUSES))
        if isinstance(statuses, str):
            statuses = [statuses]
        input_pattern = condition.params.get("input")
        output_pattern = condition.params.get("output")
        count = 0
        for event in ctx.events:
            if event_type(event) != condition.target or event.get("status") not in statuses:
                continue
            if input_pattern is not None and not json_contains(event.get("input"), input_pattern):
                continue
            if output_pattern is not None and not json_contains(event.get("output"), output_pattern):
                continue
            count += 1
        met = count > 0 if condition.kind == "action_exists" else count == 0
        return met, {**base, "met": met, "count": count}
    if condition.kind == "evidence_quote":
        quote = condition.params["quote"]
        met = quote in snapshot[condition.target]
        return met, {**base, "met": met, "quote": _clip(quote)}
    return _eval_judge(condition, base, ctx, criterion)


def _eval_node(
    node: Condition | ConditionGroup, ctx: _Context, criterion: Criterion, evidence: list[dict[str, Any]]
) -> bool | None:
    """Evaluate a condition tree left to right with short-circuiting and three-valued logic.

    ``and`` stops at the first false; ``or`` stops at the first true. Unknown
    (a judge that is disabled or failed) only matters when no decided sibling
    settles the group.
    """
    if isinstance(node, ConditionGroup):
        undecided = False
        if node.op == "and":
            for child in node.items:
                result = _eval_node(child, ctx, criterion, evidence)
                if result is False:
                    return False
                if result is None:
                    undecided = True
            return None if undecided else True
        for child in node.items:
            result = _eval_node(child, ctx, criterion, evidence)
            if result is True:
                return True
            if result is None:
                undecided = True
        return None if undecided else False
    met, item = _eval_leaf(node, ctx, criterion)
    evidence.append(item)
    return met


def _blank_criteria(rubric: Rubric) -> list[dict[str, Any]]:
    return [
        {
            "id": criterion.id,
            "title": criterion.title,
            "category": criterion.category,
            "clinicalImpact": criterion.clinical_impact,
            "taskCentrality": criterion.task_centrality,
            "weight": criterion.weight,
            "critical": criterion.critical,
            "met": None,
            "evidence": [],
        }
        for criterion in rubric.criteria
    ]


def _round_score(value: Fraction) -> float:
    return round(float(value), 6)


def _extract_case(
    events: list[dict[str, Any]], case_id_value: str
) -> tuple[list[dict[str, Any]], dict[str, Any] | None, dict[str, Any] | None, str | None]:
    """Return (evidence events, snapshot, snapshot event, runId) for one case.

    Evidence stops at the first successful submission. The snapshot is the first
    successful ``chart_snapshot`` before that submission; one written after it
    cannot repair the evidence and is ignored.
    """
    case_events = [event for event in events if isinstance(event, dict) and case_id(event) == case_id_value]
    submit_at = next((index for index, event in enumerate(case_events) if is_submission(event)), None)
    evidence = case_events if submit_at is None else case_events[: submit_at + 1]
    snapshot: dict[str, Any] | None = None
    snapshot_event: dict[str, Any] | None = None
    for event in evidence:
        found = snapshot_of(event)
        if found is not None:
            snapshot, snapshot_event = found, event
            break
    run_id = None
    for event in evidence:
        value = event.get("runId")
        if isinstance(value, str) and value:
            run_id = value
            break
    return evidence, snapshot, snapshot_event, run_id


def _snapshot_ref(event: dict[str, Any] | None) -> dict[str, Any] | None:
    if event is None:
        return None
    action_id = event.get("actionId")
    stamp = event.get("ts")
    return {
        "actionId": action_id if isinstance(action_id, str) else None,
        "ts": stamp if isinstance(stamp, str) else None,
    }


def score_events(
    rubric: Rubric,
    events: list[dict[str, Any]],
    *,
    judge: Judge | None = None,
    cache: JudgeCache | None = None,
    require_frozen: bool = True,
) -> dict[str, Any]:
    """Score one case's events against a rubric. Returns a JSON-serializable result.

    ``score`` only grades frozen rubrics. Lint's reference-run check passes
    ``require_frozen=False`` so a draft can be checked before it is frozen.
    """
    if not isinstance(rubric, Rubric):
        raise ValueError("rubric must be a parsed Rubric")
    if require_frozen and not rubric.frozen:
        raise ValueError("rubric must be frozen before scoring")
    if content_hash(rubric) != rubric.hash:
        raise ValueError("rubric hash does not match its content")
    if not isinstance(events, list) or not all(isinstance(event, dict) for event in events):
        raise ValueError("events must be a list of objects")
    if judge is not None and (not isinstance(getattr(judge, "version", None), str) or not judge.version.strip()):
        raise ValueError("judge must expose a non-empty version string")
    if cache is not None and not isinstance(cache, JudgeCache):
        raise ValueError("cache must be a JudgeCache")
    evidence_events, snapshot, snapshot_event, run_id = _extract_case(events, rubric.case_id)
    total_weight = sum(criterion.weight for criterion in rubric.criteria)
    result: dict[str, Any] = {
        "scoreVersion": SCORE_VERSION,
        "status": "ungraded",
        "reason": None,
        "rubricId": rubric.rubric_id,
        "rubricVersion": rubric.version,
        "rubricHash": rubric.hash,
        "caseId": rubric.case_id,
        "runId": run_id,
        "snapshotRef": _snapshot_ref(snapshot_event),
        "snapshotHash": None,
        "rawScore": None,
        "finalScore": None,
        "passed": None,
        "criticalMissed": None,
        "totalWeight": total_weight,
        "metWeight": None,
        "judgeVersion": judge.version if judge is not None else None,
        "criteria": _blank_criteria(rubric),
    }
    if snapshot is None:
        result["reason"] = "missing_snapshot"
        return result
    if validate_chart(snapshot):
        result["reason"] = "invalid_snapshot"
        return result
    try:
        digest = snapshot_hash(snapshot)
    except (TypeError, ValueError, UnicodeEncodeError):
        result["reason"] = "invalid_snapshot"
        return result
    result["snapshotHash"] = digest
    ctx = _Context(rubric, snapshot, digest, evidence_events, judge, cache)
    criteria_results: list[dict[str, Any]] = []
    undecided = False
    for criterion in rubric.criteria:
        evidence: list[dict[str, Any]] = []
        met = _eval_node(criterion.conditions, ctx, criterion, evidence)
        if met is None:
            undecided = True
        entry: dict[str, Any] = {
            "id": criterion.id,
            "title": criterion.title,
            "category": criterion.category,
            "clinicalImpact": criterion.clinical_impact,
            "taskCentrality": criterion.task_centrality,
            "weight": criterion.weight,
            "critical": criterion.critical,
            "met": met,
            "evidence": evidence[:MAX_EVIDENCE_ITEMS],
        }
        if len(evidence) > MAX_EVIDENCE_ITEMS:
            entry["evidenceTruncated"] = True
        criteria_results.append(entry)
    result["criteria"] = criteria_results
    if undecided:
        result["reason"] = "judge_unavailable"
        return result
    met_weight = sum(entry["weight"] for entry in criteria_results if entry["met"] is True)
    raw = Fraction(met_weight, total_weight)
    critical_missed = [entry["id"] for entry in criteria_results if entry["critical"] and entry["met"] is False]
    passed = raw >= PASS_THRESHOLD and not critical_missed
    final = raw * CRITICAL_MULTIPLIER if critical_missed else raw
    result.update(
        status="graded",
        reason=None,
        rawScore=_round_score(raw),
        finalScore=_round_score(final),
        passed=passed,
        criticalMissed=critical_missed,
        metWeight=met_weight,
    )
    return result


def check_score_result(document: Any, what: str = "score result") -> None:
    """Raise ``ValueError`` unless ``document`` has the shape ``score`` writes."""
    if not isinstance(document, dict):
        raise ValueError(f"{what}: expected an object")
    if document.get("scoreVersion") != SCORE_VERSION:
        raise ValueError(f"{what}: scoreVersion must be {SCORE_VERSION}")
    status = document.get("status")
    if status not in ("graded", "ungraded"):
        raise ValueError(f"{what}: status must be graded or ungraded")
    for key in ("rubricId", "caseId"):
        if not isinstance(document.get(key), str) or not document[key]:
            raise ValueError(f"{what}: {key} must be a non-empty string")
    version = document.get("rubricVersion")
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise ValueError(f"{what}: rubricVersion must be a positive integer")
    for key in ("rubricHash",):
        value = document.get(key)
        if not isinstance(value, str) or _HEX64.fullmatch(value) is None:
            raise ValueError(f"{what}: {key} must be 64 lowercase hexadecimal characters")
    if document.get("snapshotHash") is not None and (
        not isinstance(document["snapshotHash"], str) or _HEX64.fullmatch(document["snapshotHash"]) is None
    ):
        raise ValueError(f"{what}: snapshotHash must be 64 lowercase hexadecimal characters or null")
    for key in ("runId", "judgeVersion"):
        if document.get(key) is not None and not isinstance(document[key], str):
            raise ValueError(f"{what}: {key} must be a string or null")
    snapshot_ref = document.get("snapshotRef")
    if snapshot_ref is not None and not isinstance(snapshot_ref, dict):
        raise ValueError(f"{what}: snapshotRef must be an object or null")
    for key in ("rawScore", "finalScore"):
        value = document.get(key)
        if value is not None and (isinstance(value, bool) or not is_number(value) or not 0 <= value <= 1):
            raise ValueError(f"{what}: {key} must be a number from 0 to 1 or null")
    if document.get("passed") is not None and not isinstance(document["passed"], bool):
        raise ValueError(f"{what}: passed must be a boolean or null")
    missed = document.get("criticalMissed")
    if missed is not None and (not isinstance(missed, list) or not all(isinstance(item, str) for item in missed)):
        raise ValueError(f"{what}: criticalMissed must be a list of ids or null")
    total = document.get("totalWeight")
    if isinstance(total, bool) or not isinstance(total, int) or total <= 0:
        raise ValueError(f"{what}: totalWeight must be a positive integer")
    met_weight = document.get("metWeight")
    if met_weight is not None and (
        isinstance(met_weight, bool) or not isinstance(met_weight, int) or not 0 <= met_weight <= total
    ):
        raise ValueError(f"{what}: metWeight must be an integer from 0 to totalWeight or null")
    reason = document.get("reason")
    if status == "ungraded" and (not isinstance(reason, str) or not reason):
        raise ValueError(f"{what}: an ungraded result needs a reason")
    if status == "graded" and reason is not None:
        raise ValueError(f"{what}: a graded result must have a null reason")
    graded_fields = ("rawScore", "finalScore", "passed", "criticalMissed", "metWeight")
    if status == "graded" and any(document.get(key) is None for key in graded_fields):
        raise ValueError(f"{what}: a graded result needs every score field")
    if status == "ungraded" and any(document.get(key) is not None for key in graded_fields):
        raise ValueError(f"{what}: an ungraded result must not carry score fields")
    criteria = document.get("criteria")
    if not isinstance(criteria, list) or not criteria:
        raise ValueError(f"{what}: criteria must be a non-empty list")
    seen: set[str] = set()
    for position, entry in enumerate(criteria):
        where = f"{what}: criteria[{position}]"
        if not isinstance(entry, dict):
            raise ValueError(f"{where} must be an object")
        identifier = entry.get("id")
        if not isinstance(identifier, str) or not identifier:
            raise ValueError(f"{where}.id must be a non-empty string")
        if identifier in seen:
            raise ValueError(f"{where}.id is repeated")
        seen.add(identifier)
        if not isinstance(entry.get("title"), str) or not isinstance(entry.get("category"), str):
            raise ValueError(f"{where}: title and category must be strings")
        for key in ("clinicalImpact", "taskCentrality"):
            value = entry.get(key)
            if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 3:
                raise ValueError(f"{where}.{key} must be an integer from 0 to 3")
        weight = entry.get("weight")
        if isinstance(weight, bool) or not isinstance(weight, int) or not 0 <= weight <= 6:
            raise ValueError(f"{where}.weight must be an integer from 0 to 6")
        if not isinstance(entry.get("critical"), bool):
            raise ValueError(f"{where}.critical must be a boolean")
        met = entry.get("met")
        if met is not None and not isinstance(met, bool):
            raise ValueError(f"{where}.met must be a boolean or null")
        if status == "graded" and not isinstance(met, bool):
            raise ValueError(f"{where}.met must be a boolean in a graded result")
        evidence = entry.get("evidence")
        if not isinstance(evidence, list) or not all(
            isinstance(item, dict) and isinstance(item.get("kind"), str) and isinstance(item.get("target"), str)
            for item in evidence
        ):
            raise ValueError(f"{where}.evidence must be a list of evidence objects")


def _parse_timeout(text: str | None) -> float | None:
    if text is None:
        return None
    try:
        value = float(text)
    except ValueError:
        raise ValueError("--judge-timeout must be a number") from None
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog=f"{PROG} score", description="Score a trace against a frozen rubric")
    parser.add_argument("--rubric", type=Path, required=True, help="Frozen rubric JSON")
    parser.add_argument("--trace", type=Path, required=True, help="Trace JSONL for one case")
    parser.add_argument("--output", type=Path, help="Output JSON path; defaults to <trace>.score.json")
    parser.add_argument("--judge-cmd", help="External judge command, split like a shell line and run without a shell")
    parser.add_argument("--judge-version", help="Judge version recorded in results and cache keys")
    parser.add_argument("--judge-timeout", help=f"Judge timeout in seconds (default {DEFAULT_TIMEOUT:g}, max 600)")
    parser.add_argument("--judge-cache", type=Path, help="Directory for cached judge verdicts")
    args = parser.parse_args(argv)
    output = args.output or args.trace.with_suffix(".score.json")
    inputs = [args.rubric, args.trace]
    ensure_distinct_output(output, *inputs)
    if args.judge_cmd is None:
        if args.judge_version is not None or args.judge_timeout is not None or args.judge_cache is not None:
            raise ValueError("--judge-version, --judge-timeout and --judge-cache require --judge-cmd")
        judge: Judge | None = None
        cache: JudgeCache | None = None
    else:
        argv_judge = shlex.split(args.judge_cmd)
        if not argv_judge:
            raise ValueError("--judge-cmd must not be empty")
        version = args.judge_version
        if version is None:
            digest = hashlib.sha256("\x00".join(argv_judge).encode("utf-8")).hexdigest()[:16]
            version = f"cmd-{digest}"
        timeout = _parse_timeout(args.judge_timeout)
        judge = SubprocessJudge(argv_judge, version, DEFAULT_TIMEOUT if timeout is None else timeout)
        cache = JudgeCache(args.judge_cache) if args.judge_cache is not None else None
    rubric = load_rubric(args.rubric, verify_hash=True, require_frozen=True)
    events = load_jsonl(args.trace)
    result = score_events(rubric, events, judge=judge, cache=cache)
    dump_json(output, result)
    emit_json(
        {
            "output": str(output),
            "status": result["status"],
            "reason": result["reason"],
            "rawScore": result["rawScore"],
            "finalScore": result["finalScore"],
            "passed": result["passed"],
            "criticalMissed": result["criticalMissed"],
        }
    )
    return 0
