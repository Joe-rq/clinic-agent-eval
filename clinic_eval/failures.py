"""Two-axis failure taxonomy.

Axis 1, harness (``E`` codes): the tooling around the agent misbehaved. These
are detected from trace events, by precedence: an explicit ``failureId`` tag,
then a known ``errorCode``, then keywords in the error text of a failed event.

Axis 2, clinical (five families): the care itself fell short. These are not
guessed from the trace; they are derived from rubric results, where every
criterion declares a ``category`` (one of ten values) and the five families
are a reading-time grouping of those categories, not a separate rubric field.

Keeping the axes apart matters: a round can log almost no harness failures and
still be the worst clinically, and the reverse.
"""

from __future__ import annotations

import re
from functools import cache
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


# Codes the mock clinic uses for ordinary refusals (a call after submission, a
# malformed call, a row it would not take): they are errors in the count, but
# they are not harness failures and must not fall through to keyword matching.
NON_FAILURE_ERROR_CODES = frozenset(
    {
        "CASE_SUBMITTED",
        "INVALID_INPUT",
        "INVALID_PAYLOAD",
        "INVALID_DIAGNOSIS",
        "ALL_REJECTED",
        "PRIVACY_REJECTED",
        "SESSION_LIMIT",
    }
)

# Audit codes: the analyzer records each at most once per case.
AUDIT_CODES = frozenset({"E09", "E12", "E13", "E14"})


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
    texts = [
        (field, _normalize(text))
        for field in ERROR_TEXT_FIELDS
        if isinstance(text := _field(event, field), str) and text
    ]
    if isinstance(code, str) and code in NON_FAILURE_ERROR_CODES:
        # The refusal code itself is not a harness failure; other error text still is.
        texts = [(field, text) for field, text in texts if field != "errorCode"]
    found = _classify_texts(texts, event_type(event))
    if found is not None:
        code, word, field = found
        return Classification(code, "content", f"matched {word!r} in {field}")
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


def _normalize(text: str) -> str:
    """Split camelCase names, turn separators into spaces, lower-case."""
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", text)
    return spaced.replace("_", " ").replace("-", " ").lower()


@cache
def _word_pattern(word: str) -> re.Pattern[str]:
    # A keyword starts a word but may run on ("rate limited", "TimeoutError",
    # "no results"); what matters is that its first letter does not sit inside
    # a longer word ("empty" is not in "nonempty").
    return re.compile(rf"(?<![a-z0-9_]){re.escape(word)}")


def _phrase_in(text: str, word: str) -> bool:
    """An ASCII keyword must start a word (suffixes are allowed); Chinese matches as a substring."""
    if word.isascii():
        for match in _word_pattern(word).finditer(text):
            if word == "empty" and match.start() >= 4 and text[match.start() - 4 : match.start()] == "non ":
                continue
            return True
        return False
    return word in text


def _classify_texts(texts: list[tuple[str, str]], tool: str) -> tuple[str, str, str] | None:
    """Return ``(code, matched word, field)`` over all error texts, or ``None``.

    The word precedence is the same across fields: a rate-limit phrase in
    ``output.error`` beats a catalog word in ``errorCode``.
    """
    lowered = [(field, text.lower()) for field, text in texts]
    for word in RATE_LIMIT_WORDS:
        for field, text in lowered:
            if _phrase_in(text, word):
                return "E10", word, field
    for word in TIMEOUT_WORDS:
        for field, text in lowered:
            if _phrase_in(text, word):
                return TIMEOUT_BY_TOOL.get(tool, "E07"), word, field
    for code, words in CONTENT_HINTS:
        for word in words:
            for field, text in lowered:
                if _phrase_in(text, word):
                    return code, word, field
    return None
