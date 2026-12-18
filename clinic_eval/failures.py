"""Two-axis failure taxonomy.

Axis 1, harness (``E`` codes): the tooling around the agent misbehaved. These
are detected from trace events, by precedence: an explicit ``failureId`` tag,
then a known ``errorCode``, then keywords in the error text of a failed event.

Axis 2, clinical (five families): the care itself fell short. These are not
guessed from the trace; they are derived from rubric results, where every
criterion declares the family it belongs to.

Keeping the axes apart matters: a round can log almost no harness failures and
still be the worst clinically, and the reverse.
"""

from __future__ import annotations

from typing import Any, NamedTuple

from .schema import event_type

HARNESS_FAILURES: dict[str, str] = {
    "E01": "stale_reference",
    "E02": "submit_state_unknown",
    "E03": "catalog_semantic_mismatch",
    "E04": "empty_row_blocked",
    "E05": "async_result_wait",
    "E06": "score_pending",
    "E07": "action_timeout",
    "E08": "catalog_alias_missing",
    "E09": "trace_incomplete",
    "E10": "catalog_rate_limited",
    "E11": "patient_reply_timeout",
    "E12": "required_information_missing",
    "E13": "plan_state_mismatch",
    "E14": "time_budget_exhausted",
}

ERROR_CODE_FAILURES: dict[str, str] = {
    "STALE_REFERENCE": "E01",
    "SUBMIT_STATE_UNKNOWN": "E02",
    "CATALOG_SEMANTIC_MISMATCH": "E03",
    "EMPTY_ROW": "E04",
    "RESULTS_PENDING": "E05",
    "RESULT_WAIT_TIMEOUT": "E05",
    "SCORE_PENDING": "E06",
    "ACTION_TIMEOUT": "E07",
    "CATALOG_ALIAS_MISSING": "E08",
    "CATALOG_NOT_FOUND": "E08",
    "TRACE_INCOMPLETE": "E09",
    "RATE_LIMITED": "E10",
    "PATIENT_REPLY_TIMEOUT": "E11",
    "REQUIRED_INFORMATION_MISSING": "E12",
    "PLAN_STATE_MISMATCH": "E13",
    "TIME_BUDGET_EXHAUSTED": "E14",
}

# Where a harness is expected to put the text of an error. Keywords are only
# looked for there, never in the rest of the event: a patient reply that
# happens to mention a timeout is not a tool failure.
ERROR_TEXT_FIELDS = ("errorCode", "output.error")

RATE_LIMIT_WORDS = ("rate limit", "too many requests", "请求过于频繁", "限流")

TIMEOUT_WORDS = ("timeout", "timed out", "超时")

# A timeout means something different depending on what was being waited for.
TIMEOUT_BY_TOOL = {"results_read": "E05", "question_asked": "E11"}

# Last resort for failed events. Order is precedence: a specific cause comes
# before the generic keyword that would otherwise swallow it ("empty row
# blocks submit" is E04, not E02).
CONTENT_HINTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("E01", ("stale", "not connected", "detached")),
    ("E03", ("ambiguous", "semantic", "规格")),
    ("E04", ("empty", "空行")),
    ("E02", ("submit", "提交")),
    ("E08", ("catalog", "search", "no result", "not found", "目录", "搜索", "未找到")),
    ("E05", ("result", "结果")),
    ("E06", ("score", "评分")),
)


class Classification(NamedTuple):
    code: str
    source: str  # "tagged", "error_code" or "content"
    evidence: str


def failure_label(code: str) -> str:
    """Human-readable label such as ``E05 async_result_wait``."""
    return f"{code} {HARNESS_FAILURES[code]}" if code in HARNESS_FAILURES else code


def is_error_event(event: dict[str, Any]) -> bool:
    """True for an event that failed or that is itself an error record."""
    return event.get("status") == "failed" or event_type(event) == "error"


def classify(event: dict[str, Any]) -> Classification | None:
    """Classify one event, or return ``None`` when it shows no harness failure.

    A failed event that matches nothing stays unclassified on purpose: it is
    still counted as an error, but labelling it "trace incomplete" would hide
    that its cause is unknown.
    """
    tagged = event.get("failureId")
    if isinstance(tagged, str) and tagged in HARNESS_FAILURES:
        return Classification(tagged, "tagged", "tagged by harness")

    code = event.get("errorCode")
    if isinstance(code, str) and code in ERROR_CODE_FAILURES:
        return Classification(ERROR_CODE_FAILURES[code], "error_code", code)

    if not is_error_event(event):
        return None
    for field in ERROR_TEXT_FIELDS:
        text = _field(event, field)
        if isinstance(text, str) and text:
            found = _classify_text(text, event_type(event))
            if found is not None:
                return Classification(found[0], "content", f"matched {found[1]!r} in {field}")
    return None


def classify_failure(event: dict[str, Any]) -> str | None:
    """Return only the failure code of ``classify``."""
    found = classify(event)
    return found.code if found else None


def _field(event: dict[str, Any], path: str) -> Any:
    value: Any = event
    for key in path.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def _classify_text(text: str, tool: str) -> tuple[str, str] | None:
    """Return ``(code, matched word)`` for one error text, or ``None``."""
    lowered = text.lower()
    for word in RATE_LIMIT_WORDS:
        if word in lowered:
            return "E10", word
    for word in TIMEOUT_WORDS:
        if word in lowered:
            return TIMEOUT_BY_TOOL.get(tool, "E07"), word
    for code, words in CONTENT_HINTS:
        for word in words:
            if word in lowered:
                return code, word
    return None
