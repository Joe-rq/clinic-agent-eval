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
from .privacy import (
    IDENTITY_KEYS,
    MAX_MASK_PASSES,
    PLACEHOLDERS,
    RAW_TEXT_KEY,
    SECRET_FIELD_KEYS,
    mask_text,
    masked_segments,
    sanitize,
)


def redact_text(text: str) -> str:
    """Mask every sensitive match; each match becomes its fixed placeholder."""
    return mask_text(sanitize(text))


def _literal_strings(value: Any) -> set[str]:
    """The strings already in a document (keys and values), so placeholders can avoid them."""
    found: set[str] = set()
    stack: list[Any] = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            found.add(item)
        elif isinstance(item, dict):
            for key, child in item.items():
                if isinstance(key, str):
                    found.add(key)
                stack.append(child)
        elif isinstance(item, list):
            stack.extend(item)
    return found


class Redactor:
    """Masks one document.

    Two different values of the same kind get different placeholders
    (``[EMAIL]``, ``[EMAIL]_2``, ...), in a single text or across events, so
    that two cases that were kept apart by their ids stay apart. The same
    value always gets the same placeholder, and a placeholder never equals a
    string that was already in the document.
    """

    def __init__(self, reserved: set[str] | None = None) -> None:
        self._names: dict[str, dict[str, str]] = {}
        self._next: dict[str, int] = {}
        self._reserved: set[str] = set(reserved or ())
        self._assigned: set[str] = set()

    def _allocate(self, kind: str) -> str:
        """The next free placeholder of a kind; the counter makes it O(1) per new value."""
        base = PLACEHOLDERS[kind]
        number = self._next.get(kind, 1)
        while True:
            candidate = base if number == 1 else f"{base}_{number}"
            number += 1
            if candidate not in self._assigned and candidate not in self._reserved:
                self._assigned.add(candidate)
                self._next[kind] = number
                return candidate

    def _placeholder(self, kind: str, original: str) -> str:
        names = self._names.setdefault(kind, {})
        if original not in names:
            names[original] = self._allocate(kind)
        return names[original]

    def text(self, text: str) -> str:
        clean = sanitize(text)
        if clean != text and clean in self._reserved:
            raise ValueError("redaction would merge two distinct values")
        for _ in range(MAX_MASK_PASSES):
            segments = masked_segments(clean)
            if not segments:
                return clean
            while True:
                parts: list[str] = []
                position = 0
                for start, end, kind in segments:
                    parts += [clean[position:start], self._placeholder(kind, clean[start:end])]
                    position = end
                parts.append(clean[position:])
                candidate = "".join(parts)
                if candidate not in self._reserved:
                    clean = candidate
                    break
                # The masked text would read as another value already in the
                # document: number the first placeholder differently and retry.
                start, end, kind = segments[0]
                names = self._names.setdefault(kind, {})
                names[clean[start:end]] = self._allocate(kind)
        raise ValueError("text could not be fully masked")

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
                base_name = self.text(key)
                # A masked key can still collide with another key; a suffix with a
                # space cannot extend a credential or phone pattern. Neither entry is dropped.
                name, suffix = base_name, 2
                while name in cleaned:
                    name = f"{base_name} ({suffix})"
                    suffix += 1
                if str(key).lower() in SECRET_FIELD_KEYS and isinstance(item, str) and "=" in item:
                    cleaned[name] = "[TOKEN]"
                else:
                    cleaned[name] = self.value(item)
            return cleaned
        return value


def clean_value(value: Any) -> Any:
    return Redactor(_literal_strings(value)).value(value)


def clean_event(event: dict[str, Any]) -> dict[str, Any]:
    return clean_value(event)


def clean_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Mask a whole trace with one numbering, so ids link across events."""
    redactor = Redactor(_literal_strings(events))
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
