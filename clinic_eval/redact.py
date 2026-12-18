"""Redact contact details, credentials, identity fields and raw page dumps from a trace.

Kept: every structured field, including the question the agent asked and the
reply it received. Removed or masked: everything ``validate`` rejects, except
full-page HTML, which is reported but left for the capture side to fix.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from . import PROG
from .common import emit_json, load_jsonl, write_jsonl
from .privacy import IDENTITY_KEYS, PLACEHOLDERS, RAW_TEXT_KEY, masked_segments, sanitize


def redact_text(text: str) -> str:
    """Mask every sensitive match; each match becomes its fixed placeholder."""
    text = sanitize(text)
    segments = masked_segments(text)
    if not segments:
        return text
    parts: list[str] = []
    position = 0
    for start, end, kind in segments:
        parts += [text[position:start], PLACEHOLDERS[kind]]
        position = end
    parts.append(text[position:])
    return "".join(parts)


class Redactor:
    """Masks one document.

    Two different values of the same kind get different placeholders
    (``[EMAIL]``, ``[EMAIL]_2``, ...), in a single text or across events, so
    that two cases that were kept apart by their ids stay apart. The same
    value always gets the same placeholder.
    """

    def __init__(self) -> None:
        self._names: dict[str, dict[str, str]] = {}

    def _placeholder(self, kind: str, original: str) -> str:
        names = self._names.setdefault(kind, {})
        if original not in names:
            base = PLACEHOLDERS[kind]
            names[original] = base if not names else f"{base}_{len(names) + 1}"
        return names[original]

    def text(self, text: str) -> str:
        text = sanitize(text)
        segments = masked_segments(text)
        if not segments:
            return text
        parts: list[str] = []
        position = 0
        for start, end, kind in segments:
            parts += [text[position:start], self._placeholder(kind, text[start:end])]
            position = end
        parts.append(text[position:])
        return "".join(parts)

    def value(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            # A phone number can arrive as a JSON number; it is masked as text.
            text = str(value)
            segments = masked_segments(text)
            return self.text(text) if segments else value
        if isinstance(value, list):
            return [self.value(item) for item in value]
        if isinstance(value, dict):
            cleaned: dict[str, Any] = {}
            for key, item in value.items():
                if key == RAW_TEXT_KEY or key in IDENTITY_KEYS:
                    continue
                name = self.text(key)
                # A masked key can still collide with a literal key; neither entry is dropped.
                while name in cleaned:
                    name += "_"
                cleaned[name] = self.value(item)
            return cleaned
        return value


def clean_value(value: Any) -> Any:
    return Redactor().value(value)


def clean_event(event: dict[str, Any]) -> dict[str, Any]:
    return clean_value(event)


def clean_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Mask a whole trace with one numbering, so ids link across events."""
    redactor = Redactor()
    return [redactor.value(event) for event in events]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog=f"{PROG} redact", description="Redact a trace")
    parser.add_argument("trace", type=Path)
    parser.add_argument("--output", type=Path, required=True, help="May be the input file itself: the write is atomic")
    args = parser.parse_args(argv)
    events = clean_events(load_jsonl(args.trace))
    written = write_jsonl(args.output, events)
    emit_json({"output": str(args.output), "events": written})
    return 0
