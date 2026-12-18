"""Score one case against a frozen rubric, reading the snapshot and trace events only.

Final state comes from the case's ``chart_snapshot``; behavior checks come from
the server-written trace events up to submission. A case without a usable
snapshot is ``ungraded`` (scores are ``null``, never zero). The weighted score
is ``metWeight / totalWeight``; a missed critical criterion multiplies it by
0.4 and sets ``passed`` to false. ``passed`` needs a score of at least 0.75
and no missed critical criterion. Thresholds are compared as exact fractions.

Only authoritative events count: an event without a ``source`` field, or with
``source: "server"``. Events marked ``source: "agent"`` or anything else are
ignored, as is any event after the first successful submission.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import inspect
import json
import os
import re
import shlex
import shutil
import stat
import tempfile
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

from . import PROG
from .common import emit_json, ensure_distinct_output, is_number, load_jsonl, new_file_mode, parse_json
from .judge import (
    DEFAULT_TIMEOUT,
    MAX_JUDGE_TEXT,
    Judge,
    JudgeCache,
    SubprocessJudge,
    cache_key,
    verify_verdict,
)
from .privacy import masked_slice, safe_mask, sanitize
from .rubric import (
    ACTION_TARGETS,
    CATEGORIES,
    CONDITION_KINDS,
    Condition,
    ConditionGroup,
    Criterion,
    Rubric,
    canonical_document,
    condition_key,
    criterion_critical,
    criterion_weight,
    load_rubric,
    parse_rubric,
)
from .schema import (
    CHART_LIST_FIELDS,
    CHART_TEXT_FIELDS,
    LIST_ITEM_KEYS,
    VALID_STATUS,
    case_id,
    chart_item_value_problem,
    event_type,
    is_submission,
    validate_chart,
)

SCORE_VERSION = 1
PASS_THRESHOLD = Fraction(3, 4)
CRITICAL_MULTIPLIER = Fraction(2, 5)
DEFAULT_ACTION_STATUSES = ("success", "partial")
MAX_EVIDENCE_TEXT = 200
MAX_EVIDENCE_ITEMS = 50
_SCORE_REASONS = ("missing_snapshot", "invalid_snapshot", "judge_unavailable")
_HEX64 = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)


def _clip(value: Any, limit: int = MAX_EVIDENCE_TEXT) -> Any:
    """Mask sensitive patterns, then shorten; strings only, other scalars pass through."""
    if not isinstance(value, str):
        return value
    masked = safe_mask(sanitize(value))
    return masked if len(masked) <= limit else masked[:limit] + "…"


def _clip_span(text: str, start: int, end: int, limit: int = MAX_EVIDENCE_TEXT) -> str:
    """Mask a slice with the context of the whole text, then shorten it."""
    try:
        masked = masked_slice(text, start, end)
    except ValueError:
        masked = "[MASKED]"
    return masked if len(masked) <= limit else masked[:limit] + "…"


def _masked_value(value: Any) -> Any:
    """Deep-copy a JSON scalar/container with every string masked and clipped."""
    if isinstance(value, str):
        return _clip(value)
    if isinstance(value, dict):
        return {str(key): _masked_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_masked_value(item) for item in value]
    return value


def _masked_match(item: dict[str, Any], match_spec: dict[str, Any]) -> dict[str, Any]:
    """The matched item fields shown in evidence, masked with the item's own context."""
    shown: dict[str, Any] = {}
    for key, expected in match_spec.items():
        actual = item.get(key)
        if isinstance(expected, str) and isinstance(actual, str):
            position = actual.find(expected)
            shown[key] = _clip_span(actual, position, position + len(expected)) if position >= 0 else _clip(expected)
        else:
            shown[key] = _masked_value(expected)
    return shown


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


def is_authoritative(event: dict[str, Any]) -> bool:
    """Server-written events count; absent ``source`` or ``"server"`` is authoritative."""
    return "source" not in event or event.get("source") == "server"


def _verified_rubric(rubric: Rubric) -> Rubric:
    """Rebuild a rubric from its canonical content, bound to the stored hash.

    Weight, ``critical`` and compiled regexes are re-derived from the hashed
    semantic content, and a frozen rubric must match the hash it stored at
    freeze time; an object whose fields or nested params were altered cannot
    change how it scores.
    """
    if rubric.frozen:
        if not isinstance(rubric.stored_hash, str) or not rubric.verified or rubric.stored_hash != rubric.hash:
            raise ValueError("frozen rubric hash has not been verified against its stored hash")
        expected = rubric.stored_hash
    else:
        expected = rubric.hash
    document = {**canonical_document(rubric), "frozen": rubric.frozen, "hash": expected}
    rebuilt = parse_rubric(document, verify_hash=True, require_frozen=False)
    if not rebuilt.verified or rebuilt.hash != expected:
        raise ValueError("rubric hash does not match its stored hash")
    return rebuilt


@dataclass(frozen=True)
class _Context:
    rubric: Rubric
    snapshot: dict[str, Any]
    snapshot_hash: str
    events: list[dict[str, Any]]
    judge: Judge | None
    judge_version: str | None
    cache: JudgeCache | None


def _eval_judge(
    condition: Condition, base: dict[str, Any], ctx: _Context, criterion: Criterion
) -> tuple[bool | None, bool, dict[str, Any]]:
    text = ctx.snapshot[condition.target]
    version = ctx.judge_version
    shown_version = _clip(version, 100) if version is not None else None
    if len(text) > MAX_JUDGE_TEXT:
        return (
            None,
            False,
            {
                **base,
                "met": None,
                "error": "target text is too long for the judge",
                "errorCode": "target_text_too_long",
                "judgeVersion": shown_version,
            },
        )
    if text == "":
        # A positive verdict needs a non-empty verbatim quote, so an empty
        # field can never satisfy the condition; it is decided false.
        return (
            False,
            False,
            {
                **base,
                "met": False,
                "error": "target text is empty",
                "errorCode": "target_text_empty",
                "judgeVersion": shown_version,
            },
        )
    if ctx.judge is None:
        return (
            None,
            True,
            {
                **base,
                "met": None,
                "error": "judge_disabled",
                "errorCode": "judge_disabled",
                "judgeVersion": None,
            },
        )
    if version is None:
        return (
            None,
            True,
            {
                **base,
                "met": None,
                "error": "judge failed",
                "errorCode": "judge_failed",
                "judgeVersion": None,
            },
        )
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
    verdict = ctx.cache.get(key, text) if ctx.cache is not None else None
    if verdict is not None:
        cached = True
    else:
        try:
            response = ctx.judge.judge(request)
            verdict = verify_verdict(response, text)
        except Exception:  # any judge failure makes the condition undetermined; text is never echoed
            return (
                None,
                True,
                {
                    **base,
                    "met": None,
                    "error": "judge failed",
                    "errorCode": "judge_failed",
                    "judgeVersion": shown_version,
                },
            )
        if ctx.cache is not None:
            ctx.cache.put(key, verdict, text)
    quote = verdict["quote"]
    shown_quote = ""
    if quote:
        position = text.find(quote)
        if position >= 0:
            shown_quote = _clip_span(text, position, position + len(quote))
    return (
        verdict["met"],
        verdict["met"],
        {
            **base,
            "met": verdict["met"],
            "quote": shown_quote,
            "judgeVersion": shown_version,
            "cached": cached,
        },
    )


def _eval_leaf(condition: Condition, ctx: _Context, criterion: Criterion) -> tuple[bool | None, bool, dict[str, Any]]:
    base: dict[str, Any] = {"kind": condition.kind, "target": condition.target}
    snapshot = ctx.snapshot
    if condition.kind == "field_equals":
        value = condition.params["value"]
        actual = snapshot[condition.target]
        met = actual == value
        if met:
            shown_expected = _clip(actual)
        else:
            position = actual.find(value) if value else -1
            if value and position >= 0:
                shown_expected = _clip_span(actual, position, position + len(value))
            else:
                shown_expected = _clip(value)
        return (
            met,
            met,
            {
                **base,
                "met": met,
                "expected": shown_expected,
                "actual": _clip(actual),
            },
        )
    if condition.kind == "field_contains":
        needle = condition.params["text"]
        actual = snapshot[condition.target]
        position = actual.find(needle)
        met = position >= 0
        shown = _clip_span(actual, position, position + len(needle)) if met else _clip(needle)
        return met, met, {**base, "met": met, "text": shown}
    if condition.kind == "field_regex":
        actual = snapshot[condition.target]
        assert condition.pattern is not None
        match = condition.pattern.search(actual)
        met = match is not None
        return (
            met,
            met,
            {
                **base,
                "met": met,
                "match": _clip_span(actual, match.start(), match.end()) if match is not None else None,
            },
        )
    if condition.kind == "list_includes":
        match_spec = condition.params["match"]
        found: int | None = None
        matched_item: dict[str, Any] | None = None
        for index, item in enumerate(snapshot[condition.target]):
            if isinstance(item, dict) and all(
                key in item and _scalar_equals(item[key], value) for key, value in match_spec.items()
            ):
                found = index
                matched_item = item
                break
        met = found is not None
        shown_match = _masked_match(matched_item, match_spec) if matched_item is not None else _masked_value(match_spec)
        return met, met, {**base, "met": met, "match": shown_match, "index": found}
    if condition.kind in ("action_exists", "action_absent"):
        raw_statuses = condition.params.get("status", DEFAULT_ACTION_STATUSES)
        statuses = {raw_statuses} if isinstance(raw_statuses, str) else set(raw_statuses)
        input_pattern = condition.params.get("input")
        output_pattern = condition.params.get("output")
        count = 0
        for event in ctx.events:
            event_status = event.get("status")
            if (
                event_type(event) != condition.target
                or not isinstance(event_status, str)
                or event_status not in statuses
            ):
                continue
            if input_pattern is not None and not json_contains(event.get("input"), input_pattern):
                continue
            if output_pattern is not None and not json_contains(event.get("output"), output_pattern):
                continue
            count += 1
        met = count > 0 if condition.kind == "action_exists" else count == 0
        return met, met, {**base, "met": met, "count": count}
    if condition.kind == "evidence_quote":
        quote = condition.params["quote"]
        actual = snapshot[condition.target]
        position = actual.find(quote)
        met = position >= 0
        shown = _clip_span(actual, position, position + len(quote)) if met else _clip(quote)
        return met, met, {**base, "met": met, "quote": shown}
    return _eval_judge(condition, base, ctx, criterion)


def _eval_node(
    node: Condition | ConditionGroup, ctx: _Context, criterion: Criterion, evidence: list[dict[str, Any]]
) -> tuple[bool | None, bool, set[int]]:
    """Evaluate a condition tree left to right; return ``(met, possible, deciding evidence indices)``.

    ``met`` is three-valued: ``and`` stops at the first false, ``or`` at the
    first true. ``possible`` asks whether the criterion could be met if every
    soft-unknown judge condition (disabled or failed) were answered favorably;
    a hard-unknown condition (target text too long) can never be satisfied.
    ``deciding`` holds the evidence positions that justify the node's result,
    so truncation keeps the leaf that actually decided the criterion.
    """
    if isinstance(node, ConditionGroup):
        if node.op == "and":
            undecided = False
            possible = True
            unknown_deciders: set[int] = set()
            hard_deciders: set[int] = set()
            last_deciders: set[int] = set()
            for child in node.items:
                met, child_possible, child_deciders = _eval_node(child, ctx, criterion, evidence)
                last_deciders = child_deciders
                if met is False:
                    return False, False, child_deciders
                if met is None:
                    undecided = True
                    unknown_deciders |= child_deciders
                    if not child_possible:
                        hard_deciders |= child_deciders
                if not child_possible:
                    possible = False
            if undecided:
                deciders = hard_deciders if not possible else unknown_deciders
                return None, possible, deciders or last_deciders
            return True, True, last_deciders
        undecided = False
        possible = False
        unknown_deciders: set[int] = set()
        soft_deciders: set[int] = set()
        hard_deciders: set[int] = set()
        last_deciders: set[int] = set()
        for child in node.items:
            met, child_possible, child_deciders = _eval_node(child, ctx, criterion, evidence)
            last_deciders = child_deciders
            if met is True:
                return True, True, child_deciders
            if met is None:
                undecided = True
                unknown_deciders |= child_deciders
                if child_possible:
                    soft_deciders |= child_deciders
                else:
                    hard_deciders |= child_deciders
            if child_possible:
                possible = True
        if undecided:
            deciders = soft_deciders if possible else (hard_deciders or unknown_deciders)
            return None, possible, deciders or last_deciders
        return False, False, last_deciders
    met, possible, item = _eval_leaf(node, ctx, criterion)
    evidence.append(item)
    return met, possible, {len(evidence) - 1}


def _required_evidence_indices(
    evidence: list[dict[str, Any]], met: bool | None, possible: bool | None, deciders: set[int]
) -> set[int]:
    """Evidence positions that decide the criterion and must survive truncation."""
    required = {index for index in deciders if 0 <= index < len(evidence)}
    if evidence:
        required.add(0)
    if isinstance(met, bool):
        if evidence:
            required.add(len(evidence) - 1)
        return required
    unknown = [index for index, item in enumerate(evidence) if item.get("met") is None]
    if possible is False:
        hard = [index for index in unknown if evidence[index].get("errorCode") == "target_text_too_long"]
        if hard:
            required.add(hard[0])
    else:
        soft = [index for index in unknown if evidence[index].get("errorCode") in ("judge_disabled", "judge_failed")]
        if soft:
            required.add(soft[0])
    return required


def _select_evidence(
    evidence: list[dict[str, Any]],
    met: bool | None,
    possible: bool | None,
    required: set[int],
) -> list[dict[str, Any]]:
    """Keep the displayed evidence list bounded without dropping the deciding item."""
    if len(evidence) <= MAX_EVIDENCE_ITEMS:
        return list(evidence)
    if len(required) > MAX_EVIDENCE_ITEMS:
        priority: list[int] = []
        if isinstance(met, bool):
            priority.append(len(evidence) - 1)
        else:
            for index in sorted(required):
                if evidence[index].get("met") is None:
                    priority.append(index)
                    break
        if 0 not in priority:
            priority.append(0)
        for index in sorted(required):
            if index not in priority:
                priority.append(index)
        required = set(priority[:MAX_EVIDENCE_ITEMS])
    chosen = sorted(required)
    for index in range(len(evidence)):
        if len(chosen) >= MAX_EVIDENCE_ITEMS:
            break
        if index not in required:
            chosen.append(index)
    chosen.sort()
    return [evidence[index] for index in chosen[:MAX_EVIDENCE_ITEMS]]


def _criterion_entry(
    criterion: Criterion,
    met: bool | None,
    possible: bool | None,
    evidence: list[dict[str, Any]],
    deciders: set[int],
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "id": _clip(criterion.id, 100),
        "title": _clip(criterion.title, 500),
        "category": criterion.category,
        "clinicalImpact": criterion.clinical_impact,
        "taskCentrality": criterion.task_centrality,
        "weight": criterion.weight,
        "critical": criterion.critical,
        "met": met,
        "possible": possible,
        "evidence": _select_evidence(
            evidence, met, possible, _required_evidence_indices(evidence, met, possible, deciders)
        ),
    }
    if len(evidence) > MAX_EVIDENCE_ITEMS:
        entry["evidenceTruncated"] = True
    return entry


def _blank_criteria(rubric: Rubric) -> list[dict[str, Any]]:
    return [_criterion_entry(criterion, None, None, [], set()) for criterion in rubric.criteria]


def _round_score(value: Fraction) -> float:
    return round(float(value), 6)


def _extract_case(
    events: list[dict[str, Any]], case_id_value: str
) -> tuple[list[dict[str, Any]], Any, dict[str, Any] | None]:
    """Return (evidence events, snapshot output, snapshot event) for one case.

    Evidence stops at the first successful submission. The snapshot position is
    the first successful ``chart_snapshot`` before that submission, whatever
    its output looks like; a broken first snapshot is not repaired by a later
    one, and a snapshot written after submission is ignored.
    """
    case_events = [event for event in events if isinstance(event, dict) and case_id(event) == case_id_value]
    submit_at = next((index for index, event in enumerate(case_events) if is_submission(event)), None)
    evidence = case_events if submit_at is None else case_events[: submit_at + 1]
    snapshot: Any = None
    snapshot_event: dict[str, Any] | None = None
    for event in evidence:
        if event_type(event) == "chart_snapshot" and event.get("status") == "success":
            snapshot, snapshot_event = event.get("output"), event
            break
    return evidence, snapshot, snapshot_event


def _snapshot_ref(event: dict[str, Any] | None) -> dict[str, Any] | None:
    if event is None:
        return None
    action_id = event.get("actionId")
    stamp = event.get("ts")
    return {
        "actionId": _clip(action_id, 200) if isinstance(action_id, str) else None,
        "ts": _clip(stamp, 200) if isinstance(stamp, str) else None,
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
    if rubric.frozen and (not rubric.verified or rubric.stored_hash is None or rubric.stored_hash != rubric.hash):
        raise ValueError("frozen rubric hash has not been verified against its stored hash")
    rubric = _verified_rubric(rubric)
    if not isinstance(events, list) or not all(isinstance(event, dict) for event in events):
        raise ValueError("events must be a list of objects")
    judge_version: str | None = None
    if judge is not None:
        try:
            inspect.getattr_static(judge, "version")
        except AttributeError:
            raise ValueError("judge must expose a non-empty version string") from None
        try:
            candidate = judge.version
        except Exception:
            # A declared version property that fails at runtime makes the judge
            # unavailable; the original exception text is never surfaced.
            candidate = None
        else:
            if not isinstance(candidate, str) or not candidate.strip():
                raise ValueError("judge must expose a non-empty version string")
            judge_version = candidate
    if cache is not None and not isinstance(cache, JudgeCache):
        raise ValueError("cache must be a JudgeCache")
    authoritative = [event for event in events if is_authoritative(event)]
    for event in authoritative:
        event_status = event.get("status")
        if not isinstance(event_status, str) or event_status not in VALID_STATUS:
            raise ValueError("event status must be a known status")
        event_run_id = event.get("runId")
        if event_run_id is not None and (not isinstance(event_run_id, str) or not event_run_id.strip()):
            raise ValueError("event runId must be null or a non-empty string")
    run_ids = {value for event in authoritative for value in (event.get("runId"),) if isinstance(value, str) and value}
    if len(run_ids) > 1:
        raise ValueError("mixed runId values in the trace")
    run_id = next(iter(run_ids)) if run_ids else None
    evidence_events, snapshot, snapshot_event = _extract_case(authoritative, rubric.case_id)
    total_weight = sum(criterion.weight for criterion in rubric.criteria)
    result: dict[str, Any] = {
        "scoreVersion": SCORE_VERSION,
        "status": "ungraded",
        "reason": None,
        "rubricId": _clip(rubric.rubric_id, 100),
        "rubricVersion": rubric.version,
        "rubricHash": rubric.hash,
        "caseId": _clip(rubric.case_id, 200),
        "runId": _clip(run_id, 200),
        "snapshotRef": _snapshot_ref(snapshot_event),
        "snapshotHash": None,
        "rawScore": None,
        "finalScore": None,
        "passed": None,
        "criticalMissed": None,
        "totalWeight": total_weight,
        "metWeight": None,
        "judgeVersion": _clip(judge_version, 100) if judge is not None and judge_version is not None else None,
        "criteria": _blank_criteria(rubric),
    }
    if snapshot_event is None:
        result["reason"] = "missing_snapshot"
        return result
    if not isinstance(snapshot, dict) or validate_chart(snapshot):
        result["reason"] = "invalid_snapshot"
        return result
    try:
        digest = snapshot_hash(snapshot)
    except (TypeError, ValueError, UnicodeEncodeError):
        result["reason"] = "invalid_snapshot"
        return result
    result["snapshotHash"] = digest
    ctx = _Context(rubric, snapshot, digest, evidence_events, judge, judge_version, cache)
    criteria_results: list[dict[str, Any]] = []
    undecided = False
    for criterion in rubric.criteria:
        evidence: list[dict[str, Any]] = []
        met, possible, deciders = _eval_node(criterion.conditions, ctx, criterion, evidence)
        if met is None:
            undecided = True
        criteria_results.append(_criterion_entry(criterion, met, possible, evidence, deciders))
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


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


_JUDGE_ERROR_TEXT = {
    "judge_disabled": "judge_disabled",
    "judge_failed": "judge failed",
    "target_text_empty": "target text is empty",
    "target_text_too_long": "target text is too long for the judge",
}


def _check_evidence_item(item: dict[str, Any], where: str, judge_version: Any) -> None:
    """Check one evidence object against the exact shape and relations its kind produces."""
    kind = item.get("kind")
    met = item.get("met")
    target = item.get("target")
    if kind not in CONDITION_KINDS:
        raise ValueError(f"{where}.kind must be a known condition kind")
    base = {"kind", "target"}
    if kind == "field_equals":
        if target not in CHART_TEXT_FIELDS:
            raise ValueError(f"{where}.target must be a chart text field")
        if set(item) != base | {"met", "expected", "actual"}:
            raise ValueError(f"{where} has an invalid field_equals shape")
        if not isinstance(met, bool) or not isinstance(item["expected"], str) or not isinstance(item["actual"], str):
            raise ValueError(f"{where} has an invalid field_equals shape")
        if met and item["expected"] != item["actual"]:
            raise ValueError(f"{where}: a met field_equals needs expected == actual")
    elif kind == "field_contains":
        if target not in CHART_TEXT_FIELDS:
            raise ValueError(f"{where}.target must be a chart text field")
        if set(item) != base | {"met", "text"}:
            raise ValueError(f"{where} has an invalid field_contains shape")
        if not isinstance(met, bool) or not isinstance(item["text"], str) or not item["text"]:
            raise ValueError(f"{where} has an invalid field_contains shape")
    elif kind == "field_regex":
        if target not in CHART_TEXT_FIELDS:
            raise ValueError(f"{where}.target must be a chart text field")
        if set(item) != base | {"met", "match"} or not isinstance(met, bool):
            raise ValueError(f"{where} has an invalid field_regex shape")
        if met:
            if not isinstance(item["match"], str):
                raise ValueError(f"{where} has an invalid field_regex shape")
        elif item["match"] is not None:
            raise ValueError(f"{where} has an invalid field_regex shape")
    elif kind == "evidence_quote":
        if target not in CHART_TEXT_FIELDS:
            raise ValueError(f"{where}.target must be a chart text field")
        if set(item) != base | {"met", "quote"} or not isinstance(met, bool):
            raise ValueError(f"{where} has an invalid evidence_quote shape")
        if not isinstance(item["quote"], str) or not item["quote"]:
            raise ValueError(f"{where} has an invalid evidence_quote shape")
    elif kind == "list_includes":
        if target not in CHART_LIST_FIELDS:
            raise ValueError(f"{where}.target must be a chart list field")
        if set(item) != base | {"met", "match", "index"} or not isinstance(met, bool):
            raise ValueError(f"{where} has an invalid list_includes shape")
        match = item["match"]
        if not isinstance(match, dict) or not match:
            raise ValueError(f"{where} has an invalid list_includes shape")
        allowed = set(LIST_ITEM_KEYS[target])
        if not set(match) <= allowed:
            raise ValueError(f"{where}.match has an unknown field for {target}")
        for key, value in match.items():
            problem = chart_item_value_problem(target, key, value)
            if problem is not None:
                raise ValueError(f"{where}.match.{key} must be {problem}")
        index = item["index"]
        if met is True:
            if not _is_int(index) or index < 0:
                raise ValueError(f"{where}: a met list_includes needs a nonnegative index")
        elif index is not None:
            raise ValueError(f"{where}: an unmet list_includes must have a null index")
    elif kind in ("action_exists", "action_absent"):
        if target not in ACTION_TARGETS:
            raise ValueError(f"{where}.target must be a case tool, error or handoff")
        if set(item) != base | {"met", "count"} or not isinstance(met, bool):
            raise ValueError(f"{where} has an invalid {kind} shape")
        count = item["count"]
        if not _is_int(count) or count < 0:
            raise ValueError(f"{where} has an invalid {kind} shape")
        expected = count > 0 if kind == "action_exists" else count == 0
        if met is not expected:
            raise ValueError(f"{where}: count contradicts met")
    else:  # llm_judge
        if target not in CHART_TEXT_FIELDS:
            raise ValueError(f"{where}.target must be a chart text field")
        if "judgeVersion" not in item or not (
            item.get("judgeVersion") is None or isinstance(item.get("judgeVersion"), str)
        ):
            raise ValueError(f"{where}.judgeVersion must be a string or null")
        if item.get("judgeVersion") != judge_version:
            raise ValueError(f"{where}.judgeVersion does not match the result")
        code = item.get("errorCode")
        error_keys = base | {"met", "error", "errorCode", "judgeVersion"}
        if met is None:
            if code not in ("judge_disabled", "judge_failed", "target_text_too_long") or set(item) != error_keys:
                raise ValueError(f"{where}: an undetermined judge item needs a known errorCode and error")
            if item.get("error") != _JUDGE_ERROR_TEXT[code]:
                raise ValueError(f"{where}: judge error text is not the fixed text for {code}")
            if code == "judge_disabled" and (item.get("judgeVersion") is not None or judge_version is not None):
                raise ValueError(f"{where}: judge_disabled evidence must not carry a judgeVersion")
        elif isinstance(met, bool):
            if code == "target_text_empty":
                if set(item) != error_keys or met is not False:
                    raise ValueError(f"{where}: target_text_empty evidence must be met=false")
                if item.get("error") != _JUDGE_ERROR_TEXT["target_text_empty"]:
                    raise ValueError(f"{where}: judge error text is not the fixed text for target_text_empty")
            elif code is not None or "error" in item:
                raise ValueError(f"{where}: a decided judge verdict must not carry an errorCode or error")
            else:
                if set(item) != base | {"met", "quote", "judgeVersion", "cached"}:
                    raise ValueError(f"{where} has an invalid llm_judge verdict shape")
                if not isinstance(item["quote"], str) or not isinstance(item["cached"], bool):
                    raise ValueError(f"{where}: judge verdict evidence needs quote and cached")
                if met and not item["quote"]:
                    raise ValueError(f"{where}: a met judge verdict needs a non-empty quote")
                if not isinstance(judge_version, str) or not judge_version:
                    raise ValueError(f"{where}: a judge verdict needs a judgeVersion")
        else:
            raise ValueError(f"{where}.met must be a boolean or null")


def check_score_result(document: Any, what: str = "score result") -> None:
    """Raise ``ValueError`` unless ``document`` is a self-consistent result ``score`` could write."""
    if not isinstance(document, dict):
        raise ValueError(f"{what}: expected an object")
    version = document.get("scoreVersion")
    if isinstance(version, bool) or not isinstance(version, int) or version != SCORE_VERSION:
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
    rubric_hash = document.get("rubricHash")
    if not isinstance(rubric_hash, str) or _HEX64.fullmatch(rubric_hash) is None:
        raise ValueError(f"{what}: rubricHash must be 64 lowercase hexadecimal characters")
    snapshot_digest = document.get("snapshotHash")
    if snapshot_digest is not None and (
        not isinstance(snapshot_digest, str) or _HEX64.fullmatch(snapshot_digest) is None
    ):
        raise ValueError(f"{what}: snapshotHash must be 64 lowercase hexadecimal characters or null")
    for key in ("runId", "judgeVersion"):
        if document.get(key) is not None and not isinstance(document[key], str):
            raise ValueError(f"{what}: {key} must be a string or null")
    snapshot_ref = document.get("snapshotRef")
    if snapshot_ref is not None:
        if not isinstance(snapshot_ref, dict) or set(snapshot_ref) != {"actionId", "ts"}:
            raise ValueError(f"{what}: snapshotRef must be an object with actionId and ts, or null")
        for key in ("actionId", "ts"):
            value = snapshot_ref.get(key)
            if value is not None and not isinstance(value, str):
                raise ValueError(f"{what}: snapshotRef.{key} must be a string or null")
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
    if status == "ungraded":
        if reason not in _SCORE_REASONS:
            raise ValueError(f"{what}: reason must be one of {', '.join(_SCORE_REASONS)}")
    elif reason is not None:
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
    computed_total = 0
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
        if not isinstance(entry.get("title"), str):
            raise ValueError(f"{where}.title must be a string")
        category = entry.get("category")
        if category not in CATEGORIES:
            raise ValueError(f"{where}.category must be one of {', '.join(CATEGORIES)}")
        values = {}
        for key in ("clinicalImpact", "taskCentrality"):
            value = entry.get(key)
            if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 3:
                raise ValueError(f"{where}.{key} must be an integer from 0 to 3")
            values[key] = value
        weight = entry.get("weight")
        if (
            isinstance(weight, bool)
            or not isinstance(weight, int)
            or weight != criterion_weight(values["clinicalImpact"], values["taskCentrality"])
        ):
            raise ValueError(f"{where}.weight must equal clinicalImpact + taskCentrality")
        if weight <= 0:
            raise ValueError(f"{where}.weight must be positive")
        critical = entry.get("critical")
        if not isinstance(critical, bool) or critical is not criterion_critical(
            values["clinicalImpact"], values["taskCentrality"]
        ):
            raise ValueError(f"{where}.critical must match the two severity axes")
        computed_total += weight
        if "met" not in entry:
            raise ValueError(f"{where}.met is required")
        met = entry.get("met")
        if met is not None and not isinstance(met, bool):
            raise ValueError(f"{where}.met must be a boolean or null")
        if "possible" not in entry:
            raise ValueError(f"{where}.possible is required")
        possible = entry.get("possible")
        if possible is not None and not isinstance(possible, bool):
            raise ValueError(f"{where}.possible must be a boolean or null")
        evidence = entry.get("evidence")
        if not isinstance(evidence, list) or not all(
            isinstance(item, dict)
            and isinstance(item.get("kind"), str)
            and isinstance(item.get("target"), str)
            and "met" in item
            and (item.get("met") is None or isinstance(item.get("met"), bool))
            for item in evidence
        ):
            raise ValueError(f"{where}.evidence must be a list of evidence objects")
        if len(evidence) > MAX_EVIDENCE_ITEMS:
            raise ValueError(f"{where}.evidence holds more than {MAX_EVIDENCE_ITEMS} items")
        judge_version = document.get("judgeVersion")
        for evidence_position, item in enumerate(evidence):
            _check_evidence_item(item, f"{where}.evidence[{evidence_position}]", judge_version)
        truncated = entry.get("evidenceTruncated")
        if truncated is not None and (truncated is not True or len(evidence) != MAX_EVIDENCE_ITEMS):
            raise ValueError(f"{where}.evidenceTruncated is inconsistent with the evidence list")
        if status == "graded":
            if not isinstance(met, bool) or not isinstance(possible, bool):
                raise ValueError(f"{where}: graded criteria need boolean met and possible")
            if possible is not met:
                raise ValueError(f"{where}.possible must match met in a graded result")
            if not evidence:
                raise ValueError(f"{where}: a graded criterion needs evidence")
            if met and not any(item.get("met") is True for item in evidence):
                raise ValueError(f"{where}: a met criterion needs a satisfied evidence item")
            if not met and not any(item.get("met") is False for item in evidence):
                raise ValueError(f"{where}: an unmet criterion needs a failed evidence item")
            if evidence[-1].get("met") is not met:
                raise ValueError(f"{where}: the last evaluated evidence item contradicts met")
    if computed_total != total:
        raise ValueError(f"{what}: totalWeight does not match the criteria")
    if status == "graded":
        if snapshot_digest is None or not isinstance(snapshot_ref, dict):
            raise ValueError(f"{what}: a graded result needs a snapshot hash and ref")
        for position, entry in enumerate(criteria):
            if not isinstance(entry.get("met"), bool):
                raise ValueError(f"{what}: criteria[{position}].met must be a boolean in a graded result")
        computed_met = sum(entry["weight"] for entry in criteria if entry["met"] is True)
        computed_missed = [entry["id"] for entry in criteria if entry["critical"] and entry["met"] is False]
        raw = Fraction(computed_met, computed_total)
        final = raw * CRITICAL_MULTIPLIER if computed_missed else raw
        expected_passed = raw >= PASS_THRESHOLD and not computed_missed
        if met_weight != computed_met:
            raise ValueError(f"{what}: metWeight does not match the criteria")
        if missed != computed_missed:
            raise ValueError(f"{what}: criticalMissed does not match the criteria")
        if document["rawScore"] != _round_score(raw) or document["finalScore"] != _round_score(final):
            raise ValueError(f"{what}: scores do not match the criteria")
        if document["passed"] is not expected_passed:
            raise ValueError(f"{what}: passed does not match the criteria")
        return
    if not any(entry.get("met") is None for entry in criteria):
        raise ValueError(f"{what}: an ungraded result needs at least one undetermined criterion")
    if reason == "missing_snapshot":
        if snapshot_digest is not None or snapshot_ref is not None:
            raise ValueError(f"{what}: missing_snapshot must not carry a snapshot hash or ref")
    elif reason == "invalid_snapshot":
        if snapshot_digest is not None or not isinstance(snapshot_ref, dict):
            raise ValueError(f"{what}: invalid_snapshot must carry a snapshotRef and no snapshotHash")
    else:
        if snapshot_digest is None or not isinstance(snapshot_ref, dict):
            raise ValueError(f"{what}: judge_unavailable needs a snapshot hash and ref")
    if reason in ("missing_snapshot", "invalid_snapshot"):
        for position, entry in enumerate(criteria):
            if entry.get("met") is not None or entry.get("possible") is not None or entry.get("evidence") != []:
                raise ValueError(f"{what}: criteria[{position}] must be undetermined with empty evidence")
        return
    for position, entry in enumerate(criteria):
        where = f"{what}: criteria[{position}]"
        met = entry.get("met")
        possible = entry.get("possible")
        if not isinstance(possible, bool):
            raise ValueError(f"{where}.possible must be a boolean")
        evidence = entry["evidence"]
        if met is None:
            unknown = [item for item in evidence if item.get("met") is None]
            if not unknown:
                raise ValueError(f"{where}: an undetermined criterion needs unknown evidence")
            if possible is False:
                if not any(item.get("errorCode") == "target_text_too_long" for item in unknown):
                    raise ValueError(f"{where}: possible=false needs a target_text_too_long evidence item")
            elif not any(item.get("errorCode") in ("judge_disabled", "judge_failed") for item in unknown):
                raise ValueError(f"{where}: possible=true needs a soft-unknown evidence item")
            continue
        if possible is not met:
            raise ValueError(f"{where}.possible must match met")
        if not evidence:
            raise ValueError(f"{where}: a decided criterion needs evidence")
        if met and not any(item.get("met") is True for item in evidence):
            raise ValueError(f"{where}: a met criterion needs a satisfied evidence item")
        if not met and not any(item.get("met") is False for item in evidence):
            raise ValueError(f"{where}: an unmet criterion needs a failed evidence item")
        if evidence[-1].get("met") is not met:
            raise ValueError(f"{where}: the last evaluated evidence item contradicts met")


def _parse_timeout(text: str | None) -> float | None:
    if text is None:
        return None
    try:
        value = float(text)
    except ValueError:
        raise ValueError("--judge-timeout must be a number") from None
    return value


def _read_output_state(output: Path) -> tuple[tuple[int, int, str], bytes] | None:
    try:
        info = os.lstat(output)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise ValueError(f"cannot inspect output path: {error.strerror or 'error'}") from None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(
            "refusing to overwrite an existing output that is not a regular file; choose another --output path"
        )
    try:
        with output.open("rb") as handle:
            opened = os.fstat(handle.fileno())
            if not stat.S_ISREG(opened.st_mode) or (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                raise ValueError("output file changed while inspecting; choose another --output path")
            data = handle.read()
    except FileNotFoundError:
        return None
    except OSError as error:
        raise ValueError(f"cannot read existing output: {error.strerror or 'error'}") from None
    state = (info.st_dev, info.st_ino, hashlib.sha256(data).hexdigest())
    return state, data


def _check_output_target(output: Path, rubric: Rubric) -> tuple[int, int, str] | None:
    """Return the identity and content digest of a compatible existing score result, or None."""
    loaded = _read_output_state(output)
    if loaded is None:
        return None
    state, data = loaded
    try:
        existing = parse_json(data.decode("utf-8-sig"))
        check_score_result(existing)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise ValueError(
            "refusing to overwrite an existing output that is not a score result; choose another --output path"
        ) from None
    if (
        existing.get("rubricHash") != rubric.hash
        or existing.get("rubricVersion") != rubric.version
        or existing.get("rubricId") != _clip(rubric.rubric_id, 100)
        or existing.get("caseId") != _clip(rubric.case_id, 200)
    ):
        raise ValueError(
            "refusing to overwrite a score result with a different rubric hash, version, rubric id, or case; "
            "choose another --output path"
        )
    return state


@contextlib.contextmanager
def output_lock(output: Path) -> Any:
    """Serialize writers of the same normalized output path across processes."""
    try:
        import fcntl
    except ImportError:
        yield
        return
    base = Path(tempfile.gettempdir())
    suffix = f"-{os.getuid()}" if hasattr(os, "getuid") else ""
    directory = base / f"clinic-eval-locks{suffix}"
    try:
        directory.mkdir(mode=0o700, exist_ok=True)
        info = os.lstat(directory)
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError("output lock directory is not a directory")
        if hasattr(os, "getuid"):
            if info.st_uid != os.getuid():
                raise ValueError("output lock directory is owned by another user")
            if stat.S_IMODE(info.st_mode) & 0o077:
                os.chmod(directory, 0o700)
    except OSError:
        raise ValueError("cannot prepare output lock directory") from None
    key = hashlib.sha256(str(output).encode("utf-8")).hexdigest()
    lock_path = directory / f"{key}.lock"
    try:
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except OSError:
        raise ValueError("cannot open output lock") from None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _commit_result(output: Path, result: dict[str, Any], identity: tuple[int, int, str] | None) -> None:
    """Write the score result atomically; create exclusively or replace the verified target."""
    data = (json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
    output.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(dir=output.parent, prefix=f".{output.name}.", suffix=".tmp", delete=False)
    temp_path = Path(handle.name)
    cleanup = True
    try:
        with handle:
            handle.write(data)
        if identity is None:
            temp_path.chmod(new_file_mode())
            try:
                os.link(temp_path, output)
            except FileExistsError:
                raise ValueError(
                    "refusing to overwrite an output that appeared while scoring; choose another --output path"
                ) from None
        else:
            try:
                info = os.lstat(output)
                if not stat.S_ISREG(info.st_mode) or (info.st_dev, info.st_ino) != identity[:2]:
                    raise ValueError("output file changed while scoring; refusing to overwrite")
                with output.open("rb") as current:
                    opened = os.fstat(current.fileno())
                    existing = current.read()
            except FileNotFoundError:
                raise ValueError("output file changed while scoring; refusing to overwrite") from None
            except OSError:
                raise ValueError("output file changed while scoring; refusing to overwrite") from None
            current_state = (opened.st_dev, opened.st_ino, hashlib.sha256(existing).hexdigest())
            if current_state != identity:
                raise ValueError("output file changed while scoring; refusing to overwrite")
            shutil.copymode(output, temp_path)
            os.replace(temp_path, output)
            cleanup = False
    finally:
        if cleanup:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass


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
    raw_output = args.output or args.trace.with_suffix(".score.json")
    output = Path(os.path.normpath(os.path.abspath(raw_output)))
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
        cache = JudgeCache(args.judge_cache, protected=[*inputs, output]) if args.judge_cache is not None else None
    rubric = load_rubric(args.rubric, verify_hash=True, require_frozen=True)
    initial_identity = _check_output_target(output, rubric)
    events = load_jsonl(args.trace)
    result = score_events(rubric, events, judge=judge, cache=cache)
    with output_lock(output):
        if _check_output_target(output, rubric) != initial_identity:
            raise ValueError("output file changed while scoring; refusing to overwrite")
        _commit_result(output, result, initial_identity)
    emit_json(
        {
            "output": safe_mask(str(raw_output)),
            "status": result["status"],
            "reason": result["reason"],
            "rawScore": result["rawScore"],
            "finalScore": result["finalScore"],
            "passed": result["passed"],
            "criticalMissed": result["criticalMissed"],
        }
    )
    return 0
