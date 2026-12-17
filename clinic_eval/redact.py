"""Redact contact details, tokens, identity fields and raw page dumps from a trace.

Kept: structured fields, including the question text the agent asked and the
reply it received. Removed: identity keys, contact details, absolute personal
paths, and free ``text`` keys (raw page dumps). The question of a
``question_asked`` event is kept even when it is stored under a top-level
``text`` key.
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any

from .common import load_jsonl, write_jsonl
from .schema import event_type

EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
PHONE = re.compile(r"(?<!\d)(?:\+?86[- ]?)?1[3-9]\d{9}(?!\d)")
TOKEN = re.compile(r"(?:sk-[A-Za-z0-9]{16,}|Bearer\s+[A-Za-z0-9._-]+|Cookie\s*:\s*[^\n]+)", re.IGNORECASE)
ACCOUNT_ID = re.compile(r"\bID[：:]\s*[A-Za-z0-9_-]{4,}\b")
ABSOLUTE_PATH = re.compile(
    r"(?<![A-Za-z])[A-Za-z]:[\\/][^\s\"']+|\\\\[^\s\"']+|(?<!:)\/(?:Users|home|tmp|var|etc|opt|srv|mnt|media)\/[^\s\"']+"
)
IDENTITY_KEYS = {"demographic", "patientName", "realName", "accountId"}
OBSERVATION_BLOCKS = ("observation", "before", "after", "input", "output")


def redact_text(value: str) -> str:
    value = EMAIL.sub("[EMAIL]", value)
    value = PHONE.sub("[PHONE]", value)
    value = TOKEN.sub("[TOKEN]", value)
    value = ACCOUNT_ID.sub("ID：[ACCOUNT_ID]", value)
    value = ABSOLUTE_PATH.sub("[PATH]", value)
    return value


def clean_event(event: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, item in event.items():
        if key in IDENTITY_KEYS:
            continue
        if key == "text":
            if event_type(event) == "question_asked" and isinstance(item, str):
                result[key] = redact_text(item)
            continue
        if key in OBSERVATION_BLOCKS and isinstance(item, dict):
            result[key] = {
                sub_key: clean_value(sub_value)
                for sub_key, sub_value in item.items()
                if sub_key != "text" and sub_key not in IDENTITY_KEYS
            }
        else:
            result[key] = clean_value(item)
    return result


def clean_value(value: Any) -> Any:
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, list):
        return [clean_value(item) for item in value]
    if isinstance(value, dict):
        return {key: clean_value(item) for key, item in value.items() if key != "text" and key not in IDENTITY_KEYS}
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="clinic-eval redact", description="Redact a trace")
    parser.add_argument("trace", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    events = [clean_event(event) for event in load_jsonl(args.trace)]
    written = write_jsonl(args.output, events)
    print(json.dumps({"output": str(args.output), "events": written}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
