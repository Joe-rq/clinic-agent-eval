"""Redact contact details, credentials, identity fields and raw page dumps from a trace.

Kept: every structured field, including the question the agent asked and the
reply it received. Removed or masked: everything ``validate`` rejects.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from . import PROG
from .common import emit_json, load_jsonl, write_jsonl
from .privacy import IDENTITY_KEYS, RAW_TEXT_KEY, REDACTIONS, sanitize


def redact_text(text: str) -> str:
    text = sanitize(text)
    for _, pattern, placeholder in REDACTIONS:
        text = pattern.sub(placeholder, text)
    return text


def clean_event(event: dict[str, Any]) -> dict[str, Any]:
    return clean_value(event)


def clean_value(value: Any) -> Any:
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, list):
        return [clean_value(item) for item in value]
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            if key == RAW_TEXT_KEY or key in IDENTITY_KEYS:
                continue
            name = redact_text(key)
            # Two different keys can redact to the same placeholder; neither entry is dropped.
            while name in cleaned:
                name += "_"
            cleaned[name] = clean_value(item)
        return cleaned
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog=f"{PROG} redact", description="Redact a trace")
    parser.add_argument("trace", type=Path)
    parser.add_argument("--output", type=Path, required=True, help="May be the input file itself: the write is atomic")
    args = parser.parse_args(argv)
    events = [clean_event(event) for event in load_jsonl(args.trace)]
    written = write_jsonl(args.output, events)
    emit_json({"output": str(args.output), "events": written})
    return 0
