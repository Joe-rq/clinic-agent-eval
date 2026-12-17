"""Small shared helpers: timestamps, JSON/JSONL IO and content hashing."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def utc_now_iso() -> str:
    """Return the current UTC time as an ISO-8601 string ending in ``Z``."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_ts(value: Any) -> datetime:
    """Parse an ISO-8601 timestamp; a trailing ``Z`` means UTC."""
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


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
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    rows = [json.dumps(event, ensure_ascii=False) for event in events]
    target.write_text("\n".join(rows) + ("\n" if rows else ""), encoding="utf-8")
    return len(rows)


def load_json(path: Path | str) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def dump_json(path: Path | str, data: Any) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return target


def canonical_hash(data: Any) -> str:
    """SHA-256 of a canonical JSON encoding (sorted keys, no whitespace)."""
    payload = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
