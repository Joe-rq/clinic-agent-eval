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
    header_pairs_contain_secret,
    mask_text,
    masked_segments,
    sanitize,
    secret_field_value,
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


NUMERIC_SNAPSHOT_KEYS = frozenset({"dose", "days", "quantity", "total", "remainingSeconds"})


def _numeric_field_sensitive(value: Any) -> bool:
    """True when masking a numeric snapshot field would change its value or type."""
    stack: list[Any] = [value]
    while stack:
        item = stack.pop()
        if item is None or isinstance(item, bool):
            continue
        if isinstance(item, (int, float)):
            if masked_segments(str(item)):
                return True
        elif isinstance(item, str):
            if masked_segments(item):
                return True
        elif isinstance(item, list):
            stack.extend(item)
        elif isinstance(item, dict):
            stack.extend(item.values())
    return False


class Redactor:
    """Masks one document.

    Two different values of the same kind get different placeholders
    (``[EMAIL]``, ``[EMAIL]_2``, ...), in a single text or across events, so
    that two cases that were kept apart by their ids stay apart. The same
    value always gets the same placeholder, and a placeholder never equals a
    string that was already in the document.
    """

    def __init__(self, reserved: set[str] | None = None, forced: dict[tuple[str, str], str] | None = None) -> None:
        self._names: dict[str, dict[str, str]] = {}
        self._next: dict[str, int] = {}
        self._reserved: set[str] = set(reserved or ())
        self._assigned: set[str] = set()
        # (input text, output text, matches) of every text() call, for the final collision check.
        self._pairs: list[tuple[str, str, list[tuple[str, str]]]] = []
        # Output strings already produced and the input that produced them.
        self._seen_out: dict[str, str] = {}
        # Placeholders already committed to output; changing one would split a value.
        self._used: set[tuple[str, str]] = set()
        self.conflicts: list[tuple[str, str]] = []
        for (kind, original), placeholder in (forced or {}).items():
            self._names.setdefault(kind, {})[original] = placeholder
            self._assigned.add(placeholder)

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
        matched: list[tuple[str, str]] = []
        for _ in range(MAX_MASK_PASSES):
            segments = masked_segments(clean)
            if not segments:
                self._pairs.append((text, clean, matched))
                self._seen_out.setdefault(clean, text)
                return clean
            for _ in range(100):
                parts: list[str] = []
                position = 0
                for start, end, kind in segments:
                    parts += [clean[position:start], self._placeholder(kind, clean[start:end])]
                    position = end
                parts.append(clean[position:])
                candidate = "".join(parts)
                if candidate not in self._reserved and self._seen_out.get(candidate, text) == text:
                    originals = [(kind, clean[start:end]) for start, end, kind in segments]
                    matched += originals
                    for item in originals:
                        self._used.add(item)
                    self._seen_out[candidate] = text
                    clean = candidate
                    break
                # The masked text would read as another value already in the
                # document (or already output for another value): number the
                # first placeholder differently and retry.
                start, end, kind = segments[0]
                original = clean[start:end]
                if (kind, original) in self._used:
                    # Earlier output already fixed this value's placeholder; the
                    # whole document has to be redone with the new number.
                    self.conflicts.append((kind, original))
                self._names.setdefault(kind, {})[original] = self._allocate(kind)
            else:
                raise ValueError("text could not be fully masked")
        raise ValueError("text could not be fully masked")

    def _clean_cookie(self, value: Any) -> Any:
        """Mask every credential leaf of a structured Cookie / Set-Cookie field."""
        if isinstance(value, str):
            return self._placeholder("token", value) if value.strip() else value
        if isinstance(value, list):
            return [self._clean_cookie(item) for item in value]
        if isinstance(value, dict):
            cleaned: dict[str, Any] = {}
            for key, item in value.items():
                name = self.text(key) if isinstance(key, str) else key
                cleaned[name] = self._clean_cookie(item)
            return cleaned
        if value is None:
            return None
        return self._placeholder("token", str(value))

    def _clean_header_pairs(self, value: Any) -> Any:
        if isinstance(value, list):
            cleaned: list[Any] = []
            for item in value:
                if (
                    isinstance(item, (list, tuple))
                    and len(item) >= 2
                    and isinstance(item[0], str)
                    and secret_field_value(item[0], item[1])
                ):
                    cleaned.append([item[0], self._clean_cookie(item[1]), *[self.value(rest) for rest in item[2:]]])
                elif isinstance(item, dict):
                    name = item.get("name") if isinstance(item.get("name"), str) else item.get("key")
                    if isinstance(name, str) and secret_field_value(name, item.get("value")):
                        cleaned.append(
                            {
                                key: self._clean_cookie(child) if key == "value" else self.value(child)
                                for key, child in item.items()
                            }
                        )
                    else:
                        cleaned.append(self.value(item))
                elif isinstance(item, list) and header_pairs_contain_secret(item):
                    cleaned.append(self._clean_header_pairs(item))
                else:
                    cleaned.append(self.value(item))
            return cleaned
        return self.value(value)

    def value(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            # A phone number can arrive as a JSON number; it is masked as text.
            text = str(value)
            segments = masked_segments(text)
            return self.text(text) if segments else value
        if isinstance(value, list):
            if header_pairs_contain_secret(value):
                return self._clean_header_pairs(value)
            return [self.value(item) for item in value]
        if isinstance(value, dict):
            cleaned: dict[str, Any] = {}
            for key, item in value.items():
                if key == RAW_TEXT_KEY or key in IDENTITY_KEYS:
                    continue
                if key in NUMERIC_SNAPSHOT_KEYS and _numeric_field_sensitive(item):
                    raise ValueError(
                        "refusing to redact: a numeric chart field holds sensitive content that cannot be "
                        "rewritten without changing its type"
                    )
                base_name = self.text(key)
                # A masked key can still collide with another key; a suffix with a
                # space cannot extend a credential or phone pattern. Neither entry is dropped.
                name, suffix = base_name, 2
                while name in cleaned:
                    name = f"{base_name} ({suffix})"
                    suffix += 1
                if secret_field_value(key, item):
                    cleaned[name] = self._clean_cookie(item)
                elif header_pairs_contain_secret(item):
                    cleaned[name] = self._clean_header_pairs(item)
                else:
                    cleaned[name] = self.value(item)
            return cleaned
        return value


def _first_collision(pairs: list[tuple[str, str, list[tuple[str, str]]]]) -> str | None:
    """An output string two different inputs produced, if any."""
    seen: dict[str, str] = {}
    for raw, out, _ in pairs:
        if seen.setdefault(out, raw) != raw:
            return out
    return None


def _clean_document(value: Any, reserved: set[str]) -> Any:
    """Mask a document, repeating with fixed placeholder numbers until no value collides.

    A mapping that changed after it was used in output (or an output string
    that two different inputs produced) is fixed by pinning the placeholder
    for the rest of the run and starting over, so every occurrence of a value
    carries the same placeholder in the final output.
    """
    forced: dict[tuple[str, str], str] = {}
    for _ in range(200):
        redactor = Redactor(reserved, forced)
        cleaned = redactor.value(value)
        if redactor.conflicts:
            changed = False
            for kind, original in redactor.conflicts:
                key = (kind, original)
                placeholder = redactor._names[kind][original]
                if forced.get(key) != placeholder:
                    forced[key] = placeholder
                    changed = True
            if not changed:
                raise ValueError("redaction could not keep values apart")
            continue
        collision = _first_collision(redactor._pairs)
        if collision is None:
            return cleaned
        bumped = False
        for _, out, matched in redactor._pairs:
            if out != collision:
                continue
            for kind, original in matched:
                current = redactor._names.get(kind, {}).get(original)
                if current is not None and current in collision:
                    forced[(kind, original)] = redactor._allocate(kind)
                    bumped = True
                    break
            if bumped:
                break
        if not bumped:
            raise ValueError("redaction could not keep values apart")
    raise ValueError("redaction could not settle placeholders")


def clean_value(value: Any) -> Any:
    return _clean_document(value, _literal_strings(value))


def clean_event(event: dict[str, Any]) -> dict[str, Any]:
    return clean_value(event)


def clean_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Mask a whole trace with one numbering, so ids link across events."""
    return _clean_document(events, _literal_strings(events))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog=f"{PROG} redact", description="Redact a trace")
    parser.add_argument("trace", type=Path)
    parser.add_argument("--output", type=Path, required=True, help="May be the input file itself: the write is atomic")
    args = parser.parse_args(argv)
    events = clean_events(load_jsonl(args.trace))
    written = write_jsonl(args.output, events)
    emit_json({"output": str(args.output), "events": written})
    return 0
