"""Small shared helpers: timestamps, JSON/JSONL IO and text writing."""

from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import Any


def try_parse_ts(value: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp (a trailing ``Z`` means UTC); ``None`` when invalid."""
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def is_nonnegative_number(value: Any) -> bool:
    """True for an int or float that is not negative; booleans do not count."""
    return not isinstance(value, bool) and isinstance(value, (int, float)) and value >= 0


def write_text(path: Path | str, text: str) -> Path:
    """Write UTF-8 text, creating parent directories."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target


def load_jsonl(path: Path | str) -> list[dict[str, Any]]:
    """Load a JSONL file as a list of objects, rejecting malformed lines."""
    events: list[dict[str, Any]] = []
    with Path(path).open("r", encoding="utf-8") as handle:
        for line_no, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"line {line_no}: invalid JSON: {exc}") from exc
            if not isinstance(event, dict):
                raise ValueError(f"line {line_no}: event must be an object")
            events.append(event)
    return events


def write_jsonl(path: Path | str, events: Iterable[dict[str, Any]]) -> int:
    """Write events as JSONL and return the number of lines written."""
    rows = [json.dumps(event, ensure_ascii=False) for event in events]
    write_text(path, "\n".join(rows) + ("\n" if rows else ""))
    return len(rows)


def load_json(path: Path | str) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def dump_json(path: Path | str, data: Any) -> Path:
    return write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
