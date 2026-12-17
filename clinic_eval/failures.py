"""Two-axis failure taxonomy.

Axis 1, harness (``E`` codes): the tooling around the agent misbehaved. These
are detected from trace events, either from an explicit ``errorCode`` or from
event content.

Axis 2, clinical (five families): the care itself fell short. These are not
guessed from the trace; they are derived from rubric results, where every
criterion declares the family it belongs to (see ``rubric``).

Keeping the axes apart matters: a round can log almost no harness failures and
still be the worst clinically, and the reverse.
"""

from __future__ import annotations

import json
from typing import Any

from .schema import event_type

HARNESS_FAILURES: dict[str, tuple[str, str]] = {
    # code: (name, description)
    "E01": ("stale_reference", "元素引用过期或已脱离文档树"),
    "E02": ("submit_state_unknown", "点击提交后无法确认业务状态是否已变更"),
    "E03": ("catalog_semantic_mismatch", "选到名称相近但样本、类别或规格不符的目录项"),
    "E04": ("empty_row_blocked", "检索无结果留下空行，阻塞后续提交"),
    "E05": ("async_result_wait", "检查结果尚未返回，或等待结果超时"),
    "E06": ("score_pending", "外部评分尚未返回"),
    "E07": ("action_timeout", "单次动作超时"),
    "E08": ("catalog_alias_missing", "检索词在目录中没有对应项"),
    "E09": ("trace_incomplete", "关键状态未落盘，事后无法还原"),
    "E10": ("catalog_rate_limited", "检索触发限流"),
    "E11": ("patient_reply_timeout", "问诊后等待患者回复超时"),
    "E12": ("required_information_missing", "过敏史等必问信息未询问或未写入病历"),
    "E13": ("plan_state_mismatch", "agent 声明的意图与系统归档的状态不一致"),
    "E14": ("time_budget_exhausted", "时间预算耗尽，带着缺口被提交"),
}

CLINICAL_FAMILIES: dict[str, str] = {
    "perception": "感知：信息在病历里，agent 没问到或没看到",
    "judgment": "判断：证据权衡错误，或在该等结果时抢先行动",
    "execution": "执行：知道该做，却没有落成实际医嘱",
    "fidelity": "保真：写下的内容与系统里的实际状态不符",
    "competence": "能力：临床工作本身不达标",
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

RESULT_WAIT_TOOLS = frozenset({"results_read", "results_ready", "result_wait"})


def failure_name(code: str) -> str:
    return HARNESS_FAILURES.get(code, ("unclassified", ""))[0]


def failure_label(code: str) -> str:
    """Human-readable label such as ``E05 async_result_wait``."""
    return f"{code} {failure_name(code)}" if code in HARNESS_FAILURES else code


def classify_failure(event: dict[str, Any]) -> str | None:
    """Return the harness failure code for one event, or ``None``.

    Precedence: an explicit ``failureId`` tag, then ``errorCode``, then
    content heuristics. A submission made under an exhausted time budget is
    its own mode (E14) and is never folded into a generic timeout.
    """
    tagged = event.get("failureId")
    if tagged in HARNESS_FAILURES:
        return str(tagged)

    code = str(event.get("errorCode") or "")
    if code in ERROR_CODE_FAILURES:
        return ERROR_CODE_FAILURES[code]

    text = json.dumps(event, ensure_ascii=False).lower()
    if "rate limit" in text or "too many requests" in text or "请求过于频繁" in text:
        return "E10"
    if event.get("timeBudgetExhausted") is True or "TIME_BUDGET" in code:
        return "E14"

    tool = event_type(event)
    failed = event.get("status") == "failed" or tool == "error"
    mentions_timeout = "timeout" in text or "timed out" in text or "超时" in text
    if not failed and "timeout" not in tool and not mentions_timeout:
        return None
    if mentions_timeout or "timeout" in tool:
        # Waiting for a test result (E05) and waiting for a patient reply
        # (E11) need different fixes, so they are never merged into one code.
        if tool in RESULT_WAIT_TOOLS:
            return "E05"
        if tool == "question_asked":
            return "E11"
        return "E07"
    if "stale" in text or "not connected" in text or "detached" in text:
        return "E01"
    # Specific causes come before the generic "submit"/"catalog" keywords,
    # which they would otherwise be swallowed by.
    if "ambiguous" in text or "semantic" in text or "规格" in text:
        return "E03"
    if "empty" in text or "空行" in text:
        return "E04"
    if "submit" in text or "提交" in text:
        return "E02"
    if (
        "catalog" in text
        or "search" in text
        or "no result" in text
        or "not found" in text
        or "目录" in text
        or "搜索" in text
    ):
        return "E08"
    if "result" in text or "结果" in text:
        return "E05"
    if "score" in text or "评分" in text:
        return "E06"
    # A failed event that matches nothing is left unclassified on purpose: it is
    # still counted as an error, but labelling it "trace incomplete" would hide
    # the fact that its cause is unknown.
    return None
