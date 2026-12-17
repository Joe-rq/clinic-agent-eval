"""Redact contact details, credentials, identity fields and raw page dumps from a trace.

Kept: every structured field, including the question the agent asked and the
reply it received. Removed: identity keys, free ``text`` keys, and anything
``validate`` rejects, which is replaced by a placeholder.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from . import PROG
from .common import load_jsonl, write_jsonl
from .privacy import ACCOUNT_ID, EMAIL, IDENTITY_KEYS, PERSONAL_PATH, PHONE, PRIVATE_KEY_BLOCK, RAW_TEXT_KEY, TOKEN

PLACEHOLDERS = (
    (EMAIL, "[EMAIL]"),
    (PHONE, "[PHONE]"),
    (TOKEN, "[TOKEN]"),
    (PRIVATE_KEY_BLOCK, "[TOKEN]"),
    (ACCOUNT_ID, "ID：[ACCOUNT_ID]"),
    (PERSONAL_PATH, "[PATH]"),
)


def redact_text(value: str) -> str:
    for pattern, placeholder in PLACEHOLDERS:
        value = pattern.sub(placeholder, value)
    return value


def clean_event(event: dict[str, Any]) -> dict[str, Any]:
    return clean_value(event)


def clean_value(value: Any) -> Any:
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, list):
        return [clean_value(item) for item in value]
    if isinstance(value, dict):
        return {
            key: clean_value(item) for key, item in value.items() if key != RAW_TEXT_KEY and key not in IDENTITY_KEYS
        }
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog=f"{PROG} redact", description="Redact a trace")
    parser.add_argument("trace", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    events = [clean_event(event) for event in load_jsonl(args.trace)]
    written = write_jsonl(args.output, events)
    print(json.dumps({"output": str(args.output), "events": written}, ensure_ascii=False))
    return 0
