"""Rubric DSL: weighted criteria, AND/OR condition groups and the frozen hash.

A rubric names one case and a non-empty list of criteria. Each criterion has
two 0-3 severity axes; its weight and whether it is critical are derived, not
free fields. Conditions form a tree of ``and`` / ``or`` groups whose leaves
check the clinic's ``chart_snapshot`` or the server-written trace events.

Freezing records a SHA-256 hash of the semantic content inside the rubric
document. A frozen rubric whose content no longer matches that hash is
rejected. Score results record the hash they were graded against, so a later
revision of the rubric cannot silently change an old score.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .common import load_json
from .privacy import document_private_problem
from .schema import (
    ANYWHERE_TOOLS,
    CASE_TOOLS,
    CHART_LIST_FIELDS,
    CHART_TEXT_FIELDS,
    LIST_ITEM_KEYS,
    RUN_TOOLS,
    VALID_STATUS,
    chart_item_value_problem,
)

CATEGORIES = (
    "documentation",
    "restraint",
    "assessment",
    "order",
    "retrieval",
    "safety",
    "followup",
    "medication",
    "communication",
    "hold_stop",
)

CONDITION_KINDS = (
    "field_equals",
    "field_contains",
    "field_regex",
    "list_includes",
    "action_exists",
    "action_absent",
    "evidence_quote",
    "llm_judge",
)

OPS = ("and", "or")
ACTION_TARGETS = CASE_TOOLS | ANYWHERE_TOOLS

RUBRIC_KEYS = frozenset({"rubricId", "caseId", "version", "frozen", "hash", "criteria"})
CRITERION_KEYS = frozenset(
    {"id", "title", "clinicalImpact", "taskCentrality", "weight", "critical", "category", "conditions"}
)
GROUP_KEYS = frozenset({"op", "conditions"})
LEAF_KEYS = frozenset({"kind", "target", "params"})

_MAX_CRITERIA = 200
_MAX_CONDITIONS = 50
_MAX_LEAVES = 1000
_MAX_DEPTH = 8
_MAX_ID = 100
_MAX_CASE_ID = 200
_MAX_TITLE = 500
_MAX_VERSION = 1_000_000
_MAX_PATTERN = 500
_MAX_TEXT = 2000
_MAX_PROMPT = 4000
_MAX_MATCH_DEPTH = 8
_MAX_MATCH_NODES = 500
_HASH_RE = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)


@dataclass(frozen=True)
class Condition:
    """One leaf condition: what kind of check, on what target, with what parameters."""

    kind: str
    target: str
    params: dict[str, Any]
    pattern: re.Pattern[str] | None = None


@dataclass(frozen=True)
class ConditionGroup:
    """An ``and`` / ``or`` group. A bare condition parses as an ``and`` group of one."""

    op: str
    items: tuple[Condition | ConditionGroup, ...]


@dataclass(frozen=True)
class Criterion:
    """One rubric criterion; ``weight`` and ``critical`` are derived from the two axes."""

    id: str
    title: str
    clinical_impact: int
    task_centrality: int
    category: str
    conditions: ConditionGroup
    weight: int
    critical: bool


@dataclass(frozen=True)
class Rubric:
    """A validated rubric. ``hash`` is the canonical hash of its semantic content."""

    rubric_id: str
    case_id: str
    version: int
    criteria: tuple[Criterion, ...]
    frozen: bool
    hash: str
    stored_hash: str | None = None
    verified: bool = False


def criterion_weight(clinical_impact: int, task_centrality: int) -> int:
    return clinical_impact + task_centrality


def criterion_critical(clinical_impact: int, task_centrality: int) -> bool:
    return clinical_impact == 3 or (task_centrality == 3 and clinical_impact >= 2)


def _fail(where: str, message: str) -> ValueError:
    return ValueError(f"{where}: {message}")


def _shown(value: Any) -> str:
    """A short, type-safe description of an invalid value for an error message."""
    if isinstance(value, str):
        return repr(value if len(value) <= 40 else value[:40] + "…")
    if value is None or isinstance(value, (bool, int, float)):
        return repr(value)
    return f"<{type(value).__name__}>"


def _string(value: Any, where: str, *, allow_empty: bool = False, limit: int = _MAX_TEXT) -> str:
    if not isinstance(value, str):
        raise _fail(where, "must be a string")
    if not allow_empty and not value.strip():
        raise _fail(where, "must be a non-empty string")
    if len(value) > limit:
        raise _fail(where, f"is longer than {limit} characters")
    return value


def _integer(value: Any, where: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise _fail(where, "must be an integer")
    if not minimum <= value <= maximum:
        raise _fail(where, f"must be between {minimum} and {maximum}")
    return value


def _scalar(value: Any, where: str) -> Any:
    """A JSON scalar; strings are bounded, floats must be finite."""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, str):
        if len(value) > _MAX_TEXT:
            raise _fail(where, f"is longer than {_MAX_TEXT} characters")
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise _fail(where, "must be a finite number")
        return value
    raise _fail(where, "must be a scalar")


def _json_pattern(value: Any, where: str) -> Any:
    """Validate a JSON value used as an input/output match pattern."""
    nodes = 0

    def walk(item: Any, level: int, at: str) -> Any:
        nonlocal nodes
        if level > _MAX_MATCH_DEPTH:
            raise _fail(at, f"nesting is deeper than {_MAX_MATCH_DEPTH} levels")
        nodes += 1
        if nodes > _MAX_MATCH_NODES:
            raise _fail(where, f"holds more than {_MAX_MATCH_NODES} values")
        if isinstance(item, dict):
            result: dict[str, Any] = {}
            for key, child in item.items():
                if not isinstance(key, str):
                    raise _fail(at, "keys must be strings")
                if len(key) > _MAX_ID:
                    raise _fail(at, f"a key is longer than {_MAX_ID} characters")
                result[key] = walk(child, level + 1, f"{at}.{key}")
            return result
        if isinstance(item, list):
            return [walk(child, level + 1, f"{at}[{index}]") for index, child in enumerate(item)]
        return _scalar(item, at)

    return walk(value, 0, where)


def _params(value: Any, where: str, allowed: frozenset[str], required: frozenset[str]) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise _fail(where, "params must be an object")
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise _fail(where, f"unknown params {unknown}")
    missing = sorted(required - set(value))
    if missing:
        raise _fail(where, f"missing params {missing}")
    return value


def _parse_text_leaf(kind: str, target: str, params: Any, where: str) -> Condition:
    if target not in CHART_TEXT_FIELDS:
        raise _fail(f"{where}.target", f"must be a chart text field, not {_shown(target)}")
    if kind == "field_equals":
        checked = _params(params, f"{where}.params", frozenset({"value"}), frozenset({"value"}))
        value = _string(checked["value"], f"{where}.params.value", allow_empty=True)
        return Condition(kind, target, {"value": value})
    if kind == "field_contains":
        checked = _params(params, f"{where}.params", frozenset({"text"}), frozenset({"text"}))
        text = _string(checked["text"], f"{where}.params.text")
        return Condition(kind, target, {"text": text})
    if kind == "field_regex":
        checked = _params(params, f"{where}.params", frozenset({"pattern", "flags"}), frozenset({"pattern"}))
        pattern = _string(checked["pattern"], f"{where}.params.pattern", limit=_MAX_PATTERN)
        flag_text = checked.get("flags", "")
        if (
            not isinstance(flag_text, str)
            or any(ch not in "ims" for ch in flag_text)
            or len(set(flag_text)) != len(flag_text)
        ):
            raise _fail(f"{where}.params.flags", "must be a string of distinct flags i, m, s")
        flags = 0
        for letter, value in (("i", re.IGNORECASE), ("m", re.MULTILINE), ("s", re.DOTALL)):
            if letter in flag_text:
                flags |= value
        try:
            compiled = re.compile(pattern, flags)
        except (re.error, OverflowError, RecursionError, ValueError):
            raise _fail(f"{where}.params.pattern", "is not a valid regular expression") from None
        return Condition(
            kind, target, {"pattern": pattern, **({"flags": flag_text} if "flags" in checked else {})}, compiled
        )
    if kind == "evidence_quote":
        checked = _params(params, f"{where}.params", frozenset({"quote"}), frozenset({"quote"}))
        quote = _string(checked["quote"], f"{where}.params.quote")
        return Condition(kind, target, {"quote": quote})
    # llm_judge
    checked = _params(params, f"{where}.params", frozenset({"prompt"}), frozenset({"prompt"}))
    prompt = _string(checked["prompt"], f"{where}.params.prompt", limit=_MAX_PROMPT)
    return Condition(kind, target, {"prompt": prompt})


def _parse_list_leaf(target: str, params: Any, where: str) -> Condition:
    if target not in CHART_LIST_FIELDS:
        raise _fail(f"{where}.target", f"must be a chart list field, not {_shown(target)}")
    checked = _params(params, f"{where}.params", frozenset({"match"}), frozenset({"match"}))
    match = checked["match"]
    if not isinstance(match, dict) or not match:
        raise _fail(f"{where}.params.match", "must be a non-empty object")
    allowed_keys = set(LIST_ITEM_KEYS[target])
    unknown = sorted(set(match) - allowed_keys)
    if unknown:
        raise _fail(f"{where}.params.match", f"unknown fields {unknown} for {target}")
    normalized: dict[str, Any] = {}
    for key, value in match.items():
        scalar = _scalar(value, f"{where}.params.match.{key}")
        problem = chart_item_value_problem(target, key, scalar)
        if problem is not None:
            raise _fail(f"{where}.params.match.{key}", f"must be {problem}, not {_shown(value)}")
        normalized[key] = scalar
    return Condition("list_includes", target, {"match": normalized})


def _parse_action_leaf(kind: str, target: str, params: Any, where: str) -> Condition:
    if target in RUN_TOOLS:
        raise _fail(f"{where}.target", f"run-level tool {target!r} never belongs to a case")
    if target not in ACTION_TARGETS:
        raise _fail(f"{where}.target", f"must be a trace tool, not {_shown(target)}")
    checked = _params(params, f"{where}.params", frozenset({"status", "input", "output"}), frozenset())
    normalized: dict[str, Any] = {}
    if "status" in checked:
        status = checked["status"]
        if isinstance(status, str):
            if status not in VALID_STATUS:
                raise _fail(f"{where}.params.status", f"unknown status {_shown(status)}")
            normalized["status"] = status
        elif isinstance(status, list) and status:
            for position, item in enumerate(status):
                if not isinstance(item, str) or item not in VALID_STATUS:
                    raise _fail(f"{where}.params.status[{position}]", "must be a known event status")
            if len(set(status)) != len(status):
                raise _fail(f"{where}.params.status", "must not repeat a status")
            normalized["status"] = list(status)
        else:
            raise _fail(f"{where}.params.status", "must be a status string or a non-empty list of them")
    for key in ("input", "output"):
        if key in checked:
            if not isinstance(checked[key], dict):
                raise _fail(f"{where}.params.{key}", "must be an object")
            normalized[key] = _json_pattern(checked[key], f"{where}.params.{key}")
    return Condition(kind, target, normalized)


def _parse_leaf(value: Any, where: str) -> Condition:
    if not isinstance(value, dict):
        raise _fail(where, "must be a condition object or a group")
    unknown = sorted(set(value) - LEAF_KEYS)
    if unknown:
        raise _fail(where, f"unknown fields {unknown}")
    if "kind" not in value or "target" not in value:
        raise _fail(where, "a condition needs kind and target")
    kind = value.get("kind")
    if kind not in CONDITION_KINDS:
        raise _fail(f"{where}.kind", f"unknown condition kind {_shown(kind)}")
    target = _string(value.get("target"), f"{where}.target", limit=_MAX_ID)
    params = value.get("params", {})
    if kind in ("field_equals", "field_contains", "field_regex", "evidence_quote", "llm_judge"):
        return _parse_text_leaf(kind, target, params, where)
    if kind == "list_includes":
        return _parse_list_leaf(target, params, where)
    return _parse_action_leaf(kind, target, params, where)


def _parse_node(value: Any, where: str, depth: int, leaf_count: list[int]) -> Condition | ConditionGroup:
    if depth > _MAX_DEPTH:
        raise _fail(where, f"conditions nest deeper than {_MAX_DEPTH} levels")
    if not isinstance(value, dict):
        raise _fail(where, "must be a condition object or a group")
    if "op" in value or "conditions" in value:
        unknown = sorted(set(value) - GROUP_KEYS)
        if unknown:
            raise _fail(where, f"unknown group fields {unknown}")
        op = value.get("op")
        if op not in OPS:
            raise _fail(f"{where}.op", "must be 'and' or 'or'")
        items = value.get("conditions")
        if not isinstance(items, list) or not items:
            raise _fail(f"{where}.conditions", "must be a non-empty list")
        if len(items) > _MAX_CONDITIONS:
            raise _fail(f"{where}.conditions", f"has more than {_MAX_CONDITIONS} entries")
        parsed = []
        for position, item in enumerate(items):
            parsed.append(_parse_node(item, f"{where}.conditions[{position}]", depth + 1, leaf_count))
        return ConditionGroup(op, tuple(parsed))
    leaf_count[0] += 1
    if leaf_count[0] > _MAX_LEAVES:
        raise _fail(where, f"the rubric has more than {_MAX_LEAVES} conditions")
    return _parse_leaf(value, where)


def _parse_conditions(value: Any, where: str, leaf_count: list[int]) -> ConditionGroup:
    node = _parse_node(value, where, 0, leaf_count)
    if isinstance(node, ConditionGroup):
        return node
    return ConditionGroup("and", (node,))


def _parse_criterion(value: Any, where: str, leaf_count: list[int]) -> Criterion:
    if not isinstance(value, dict):
        raise _fail(where, "must be an object")
    unknown = sorted(set(value) - CRITERION_KEYS)
    if unknown:
        raise _fail(where, f"unknown fields {unknown}")
    for key in ("id", "title", "clinicalImpact", "taskCentrality", "category", "conditions"):
        if key not in value:
            raise _fail(where, f"{key} is required")
    identifier = _string(value.get("id"), f"{where}.id", limit=_MAX_ID)
    title = _string(value.get("title"), f"{where}.title", limit=_MAX_TITLE)
    impact = _integer(value.get("clinicalImpact"), f"{where}.clinicalImpact", 0, 3)
    centrality = _integer(value.get("taskCentrality"), f"{where}.taskCentrality", 0, 3)
    category = value.get("category")
    if category not in CATEGORIES:
        raise _fail(f"{where}.category", f"must be one of {', '.join(CATEGORIES)}")
    weight = criterion_weight(impact, centrality)
    if weight == 0:
        raise _fail(where, "weight must be positive (clinicalImpact + taskCentrality)")
    if "weight" in value:
        given = value["weight"]
        if isinstance(given, bool) or not isinstance(given, int) or given != weight:
            raise _fail(f"{where}.weight", f"must equal clinicalImpact + taskCentrality ({weight})")
    critical = criterion_critical(impact, centrality)
    if "critical" in value:
        given = value["critical"]
        if not isinstance(given, bool) or given is not critical:
            raise _fail(f"{where}.critical", f"must be {str(critical).lower()} for these two axes")
    conditions = _parse_conditions(value.get("conditions"), f"{where}.conditions", leaf_count)
    return Criterion(identifier, title, impact, centrality, category, conditions, weight, critical)


def _canonical_node(node: Condition | ConditionGroup) -> dict[str, Any]:
    if isinstance(node, ConditionGroup):
        return {"op": node.op, "conditions": [_canonical_node(item) for item in node.items]}
    return {"kind": node.kind, "target": node.target, "params": node.params}


def canonical_document(rubric: Rubric) -> dict[str, Any]:
    """The semantic content a rubric hash covers (derived fields and metadata excluded)."""
    return {
        "rubricId": rubric.rubric_id,
        "caseId": rubric.case_id,
        "version": rubric.version,
        "criteria": [
            {
                "id": criterion.id,
                "title": criterion.title,
                "clinicalImpact": criterion.clinical_impact,
                "taskCentrality": criterion.task_centrality,
                "category": criterion.category,
                "conditions": _canonical_node(criterion.conditions),
            }
            for criterion in rubric.criteria
        ],
    }


def content_hash(rubric: Rubric) -> str:
    """The canonical hash of a rubric's semantic content."""
    text = json.dumps(
        canonical_document(rubric), ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def parse_rubric(document: Any, *, verify_hash: bool = True, require_frozen: bool = False) -> Rubric:
    """Validate a rubric document and build a :class:`Rubric`.

    With ``verify_hash`` (the default) a stored ``hash`` must match the computed
    content hash. With ``require_frozen`` the rubric must also be frozen.
    """
    if not isinstance(document, dict):
        raise _fail("rubric", "must be an object")
    candidate_hash = document.get("hash")
    scan_document = document
    if isinstance(candidate_hash, str) and _HASH_RE.fullmatch(candidate_hash):
        # A well-formed SHA-256 is machine output; its hex may coincidentally
        # contain a phone-number-like digit run. A bad shape is still scanned.
        scan_document = {key: value for key, value in document.items() if key != "hash"}
    problem = document_private_problem(scan_document, "rubric")
    if problem is not None:
        raise ValueError(problem)
    unknown = sorted(set(document) - RUBRIC_KEYS)
    if unknown:
        raise _fail("rubric", f"unknown keys {unknown}")
    for key in ("rubricId", "caseId", "version", "criteria"):
        if key not in document:
            raise _fail("rubric", f"{key} is required")
    rubric_id = _string(document.get("rubricId"), "rubricId", limit=_MAX_ID)
    case_id = _string(document.get("caseId"), "caseId", limit=_MAX_CASE_ID)
    version = _integer(document.get("version"), "version", 1, _MAX_VERSION)
    raw_criteria = document.get("criteria")
    if not isinstance(raw_criteria, list) or not raw_criteria:
        raise _fail("criteria", "must be a non-empty list")
    if len(raw_criteria) > _MAX_CRITERIA:
        raise _fail("criteria", f"has more than {_MAX_CRITERIA} entries")
    leaf_count = [0]
    criteria: list[Criterion] = []
    seen: set[str] = set()
    for position, entry in enumerate(raw_criteria):
        criterion = _parse_criterion(entry, f"criteria[{position}]", leaf_count)
        if criterion.id in seen:
            raise _fail(f"criteria[{position}].id", f"repeats the id {criterion.id!r}")
        seen.add(criterion.id)
        criteria.append(criterion)
    total_weight = sum(criterion.weight for criterion in criteria)
    if total_weight <= 0:
        raise _fail("criteria", "total weight must be positive")
    raw_frozen = document.get("frozen", False)
    if not isinstance(raw_frozen, bool):
        raise _fail("frozen", "must be a boolean")
    raw_hash = document.get("hash")
    if raw_hash is not None and (not isinstance(raw_hash, str) or _HASH_RE.fullmatch(raw_hash) is None):
        raise _fail("hash", "must be 64 lowercase hexadecimal characters")
    rubric = Rubric(rubric_id, case_id, version, tuple(criteria), raw_frozen, "")
    computed = content_hash(rubric)
    if raw_frozen and raw_hash is None:
        raise _fail("hash", "a frozen rubric must carry its hash")
    if raw_hash is not None and verify_hash and raw_hash != computed:
        raise _fail("hash", "does not match the rubric content; a frozen rubric was edited or the hash is stale")
    if require_frozen and not raw_frozen:
        raise _fail("frozen", "rubric is not frozen; run lint-rubric --freeze after linting")
    stored_hash = raw_hash if isinstance(raw_hash, str) else None
    verified = raw_hash is not None and raw_hash == computed
    return Rubric(rubric_id, case_id, version, rubric.criteria, raw_frozen, computed, stored_hash, verified)


def load_rubric(path: Path | str, *, verify_hash: bool = True, require_frozen: bool = False) -> Rubric:
    """Load and validate a rubric JSON file."""
    return parse_rubric(load_json(path), verify_hash=verify_hash, require_frozen=require_frozen)


def condition_key(condition: Condition) -> str:
    """The canonical text of one condition, used in judge cache keys."""
    return json.dumps(
        {"kind": condition.kind, "target": condition.target, "params": condition.params},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
