"""Small shared helpers: timestamps, numbers, JSON/JSONL IO and text output."""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import stat
import sys
import tempfile
import unicodedata
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

# Nesting deeper than this is rejected when a trace is loaded, before any
# recursive walker sees it.
MAX_DEPTH = 64

# RFC 3339, pinned. ``datetime.fromisoformat`` accepts more from Python 3.11
# on, and whether a trace is valid must not depend on the interpreter. At most
# six fractional digits: the parser keeps microseconds, and a timestamp finer
# than that would be silently rounded into the wrong order.
_TIMESTAMP = re.compile(
    r"(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,6}))?(Z|[+-]\d{2}:\d{2})?\Z", re.ASCII
)
_THE_END = datetime.max.replace(tzinfo=timezone.utc)


def try_parse_ts(value: Any) -> datetime | None:
    """Parse an RFC 3339 timestamp such as ``2026-01-01T00:00:00.123Z``.

    A timezone is required. Returns ``None`` for anything else, including more
    than six fractional digits.
    """
    if not isinstance(value, str):
        return None
    match = _TIMESTAMP.fullmatch(value)
    if match is None or match.group(8) is None:
        return None
    year, month, day, hour, minute, second, fraction, zone = match.groups()
    microsecond = int(fraction.ljust(6, "0")) if fraction else 0
    try:
        stamp = datetime(int(year), int(month), int(day), int(hour), int(minute), int(second), microsecond)
    except ValueError:
        return None
    offset = timedelta(0)
    if zone != "Z":
        hours, minutes = int(zone[1:3]), int(zone[4:6])
        if hours > 23 or minutes > 59:
            return None
        offset = timedelta(hours=hours, minutes=minutes) * (1 if zone[0] == "+" else -1)
    return stamp.replace(tzinfo=timezone(offset))


def is_naive_ts(value: Any) -> bool:
    """True for a well-formed timestamp that merely lacks a timezone."""
    if not isinstance(value, str):
        return False
    match = _TIMESTAMP.fullmatch(value)
    return match is not None and match.group(8) is None


def in_time_order(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Sort records by their ``ts``, keeping the original order of ties.

    Records whose ``ts`` cannot be parsed go last.
    """

    def key(item: tuple[int, dict[str, Any]]) -> tuple[datetime, int]:
        return (try_parse_ts(item[1].get("ts")) or _THE_END, item[0])

    return [item for _, item in sorted(enumerate(items), key=key)]


def has_visible_text(value: Any) -> bool:
    """True when a string holds at least one visible character.

    Whitespace, control characters and format characters (zero-width space,
    BOM) do not count: a question made of them is not a question.
    """
    if not isinstance(value, str):
        return False
    for ch in value:
        if ch.isspace():
            continue
        if unicodedata.category(ch)[0] in ("C", "Z"):
            continue
        return True
    return False


def is_number(value: Any) -> bool:
    """True for a finite int or float; booleans do not count.

    Integers are finite whatever their size; only floats are checked with
    ``isfinite``, which would overflow on a huge integer.
    """
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    return isinstance(value, float) and math.isfinite(value)


def is_nonnegative_number(value: Any) -> bool:
    return is_number(value) and value >= 0


def emit_json(data: Any, stream: Any = None, indent: int | None = None) -> None:
    """Print JSON that is valid UTF-8 even when the data holds odd characters."""
    text = json.dumps(data, ensure_ascii=False, indent=indent, default=str, allow_nan=False)
    print(text.encode("utf-8", "backslashreplace").decode("utf-8"), file=stream or sys.stdout)


def write_text(path: Path | str, text: str) -> Path:
    """Write UTF-8 text atomically.

    The content is encoded first and written to a temporary file next to the
    target; the target is replaced only once the new content is complete, so
    a failure never truncates a file that already exists. Lone surrogates,
    which cannot be encoded, are written as escape sequences.

    A symbolic link is written through, as a shell redirection would: the
    file it points at is replaced and the link stays a link. A file with
    more than one hard link is refused, because replacing one name would
    leave the old content under the others.
    """
    target = Path(path)
    if target.is_symlink():
        target = target.resolve()
    data = text.encode("utf-8", errors="backslashreplace")
    if target.exists():
        mode = target.stat().st_mode
        if not stat.S_ISREG(mode):
            raise ValueError(f"refusing to replace {target.name}: not a regular file")
        if target.stat().st_nlink > 1:
            raise ValueError(f"refusing to replace {target.name}: the file has more than one hard link")
    target.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp", delete=False)
    temporary = Path(handle.name)
    try:
        with handle:
            handle.write(data)
        # NamedTemporaryFile creates 0600; keep the permissions a normal write would have:
        # the old file's mode, or for a new file the process umask applied to 0666.
        if target.exists():
            shutil.copymode(target, temporary)
        else:
            temporary.chmod(_new_file_mode())
        os.replace(temporary, target)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    return target


def _new_file_mode() -> int:
    """The mode a plain open() would give a new file: 0666 without the umask bits."""
    umask = os.umask(0)
    os.umask(umask)
    return 0o666 & ~umask


def ensure_distinct_output(output: Path | str, *sources: Path | str) -> None:
    """Refuse an ``--output`` that names any input file: it would overwrite it.

    Files are compared by identity when both exist (which also catches case
    differences on a case-insensitive file system and symlinks) and by their
    resolved path otherwise.
    """
    for source in sources:
        if _same_file(Path(output), Path(source)):
            raise ValueError(f"--output must differ from the input file ({source})")


def _same_file(left: Path, right: Path) -> bool:
    # ``dir/../x`` names x even when dir does not exist yet.
    left_norm = os.path.normpath(os.path.abspath(left))
    right_norm = os.path.normpath(os.path.abspath(right))
    if left_norm == right_norm:
        return True
    if left.exists() and right.exists():
        try:
            return os.path.samefile(left, right)
        except OSError:
            pass
    try:
        if left.resolve() == right.resolve():
            return True
    except OSError:
        pass
    if right.exists():
        # Same name up to case when one of them exists: same file on a
        # case-insensitive file system, a different name on a case-sensitive one.
        # The input can be a symlink, so its resolved target is compared too.
        try:
            target: str | None = os.path.normpath(os.path.abspath(right.resolve()))
        except OSError:
            target = None
        for candidate in (right_norm, target):
            if candidate is None or left_norm.lower() != candidate.lower():
                continue
            try:
                return os.path.samefile(
                    candidate, os.path.join(os.path.dirname(candidate), os.path.basename(left_norm))
                )
            except OSError:
                continue
    return False


def load_jsonl(path: Path | str) -> list[dict[str, Any]]:
    """Load a JSONL file as a list of objects.

    Malformed JSON, the non-standard constants ``NaN`` / ``Infinity``, numbers
    that overflow to infinity, duplicate keys and nesting deeper than
    ``MAX_DEPTH`` all raise ``ValueError`` naming the line.
    """
    events: list[dict[str, Any]] = []
    # Read bytes and decode line by line: a text wrapper may decode in
    # blocks, and then a bad byte cannot be pinned to a line.
    with Path(path).open("rb") as handle:
        for line_no, raw in enumerate(handle, start=1):
            if line_no == 1 and raw.startswith(b"\xef\xbb\xbf"):
                raw = raw[3:]
            try:
                line = raw.decode("utf-8")
            except UnicodeDecodeError as error:
                raise ValueError(f"line {line_no}: invalid UTF-8: {error}") from error
            if not line.strip():
                continue
            try:
                event = _strict_loads(line)
            except (ValueError, RecursionError) as error:
                raise ValueError(f"line {line_no}: invalid JSON: {error}") from error
            if not isinstance(event, dict):
                raise ValueError(f"line {line_no}: event must be an object")
            if _depth(event) > MAX_DEPTH:
                raise ValueError(f"line {line_no}: nesting deeper than {MAX_DEPTH} levels")
            events.append(event)
    return events


def _strict_loads(text: str) -> Any:
    return json.loads(
        text, parse_constant=_reject_constant, parse_float=_finite_float, object_pairs_hook=_no_duplicate_keys
    )


def parse_json(text: str, max_depth: int = MAX_DEPTH) -> Any:
    """Parse strict JSON: no duplicate keys, finite round-trippable floats, bounded nesting."""
    try:
        value = _strict_loads(text)
    except RecursionError:
        raise ValueError(f"nesting deeper than {max_depth} levels") from None
    if _depth(value) > max_depth:
        raise ValueError(f"nesting deeper than {max_depth} levels")
    return value


def _reject_constant(name: str) -> Any:
    raise ValueError(f"{name} is not valid JSON")


def _finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("number is out of range for a float")
    # A float keeps about 15-17 significant digits. A literal that does not
    # survive the round trip would be silently changed by any rewrite. An
    # exponent too large for Decimal to read at all (``1e-99999999999999999999``)
    # underflows to 0.0, and is no more exact than any other lost digit.
    try:
        exact = Decimal(text)
    except InvalidOperation as error:
        raise ValueError("number cannot be represented exactly as a float") from error
    if exact != Decimal(repr(value)):
        raise ValueError("number cannot be represented exactly as a float")
    return value


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    mapping: dict[str, Any] = {}
    for key, value in pairs:
        if key in mapping:
            # The key itself is not repeated: it can be anything, a contact
            # address included.
            raise ValueError("duplicate key")
        mapping[key] = value
    return mapping


def nesting_depth(value: Any) -> int:
    """Number of nested container levels under ``value``."""
    return _depth(value)


def _depth(value: Any) -> int:
    """Number of nested container levels under ``value`` (iterative)."""
    deepest = 0
    stack = [(value, 0)]
    while stack:
        item, level = stack.pop()
        if not isinstance(item, (dict, list)):
            continue
        deepest = max(deepest, level + 1)
        stack.extend((child, level + 1) for child in (item.values() if isinstance(item, dict) else item))
    return deepest


def write_jsonl(path: Path | str, events: Iterable[dict[str, Any]]) -> int:
    """Write events as JSONL and return the number of lines written."""
    rows = [json.dumps(event, ensure_ascii=False, allow_nan=False) for event in events]
    write_text(path, "\n".join(rows) + ("\n" if rows else ""))
    return len(rows)


def load_json(path: Path | str) -> Any:
    try:
        return _strict_loads(Path(path).read_text(encoding="utf-8-sig"))
    except (ValueError, RecursionError) as error:
        raise ValueError(f"invalid JSON in {path}: {error}") from error


def dump_json(path: Path | str, data: Any) -> Path:
    return write_text(path, json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
