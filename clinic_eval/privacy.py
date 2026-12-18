"""What must not appear in a trace, defined once.

``validate`` rejects what these rules find and ``redact`` masks or removes it.
They share this module so that "validate rejects it" always means "redact can
clean it". ``leak-scan`` applies the contact and credential rules to source
trees, with a narrower path rule of its own.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

# The lookbehind keeps this linear: the local part is only tried where it
# starts, so a long run of characters without "@" is scanned once.
EMAIL = re.compile(r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
PHONE = re.compile(r"(?<!\d)(?:\+?86[- ]?)?1[3-9]\d{9}(?!\d)")
# A cookie must look like one (``name=value``): a sentence such as
# "I ate a Cookie: two of them" is not a credential.
TOKEN = re.compile(
    r"(?:sk-[A-Za-z0-9]{16,}|(?<![\w-])Bearer\s+[A-Za-z0-9._~+/=-]{8,}|(?<![\w-])Cookie\s*:\s*[^\s=]+=[^\n]+)",
    re.IGNORECASE,
)

_PEM_BEGIN = r"-----BEGIN [A-Z ]*PRIVATE KEY-----"
_PEM_END = r"-----END [A-Z ]*PRIVATE KEY-----"
# The whole block, so that redaction removes the key material and not just its header.
PRIVATE_KEY_BLOCK = re.compile(rf"{_PEM_BEGIN}.*?(?:{_PEM_END}|\Z)", re.DOTALL)
# Line-level form for scanners that work one line at a time.
PRIVATE_KEY_HEADER = re.compile(_PEM_BEGIN)

_HOME_DIRS = "Users|home"
_MACHINE_DIRS = f"{_HOME_DIRS}|root|tmp|var|etc|opt|srv|mnt|media"
# A machine path has to start a path of its own: not after a scheme, a slash,
# a dot or a word character, so that URLs and relative paths are left alone.
_NOT_A_PATH_START = r"(?<![\w:/\\.\-])"
# Trace rule: any drive path, UNC path or machine-specific directory. A trace
# must stay portable and anonymous.
PERSONAL_PATH = re.compile(
    rf"(?<![A-Za-z])[A-Za-z]:[\\/][^\s\"']+|\\\\[^\s\"']+|{_NOT_A_PATH_START}/(?:{_MACHINE_DIRS})/[^\s\"']+"
)
# Source-tree rule is narrower: documentation legitimately mentions system
# directories such as ``/etc``.
SOURCE_HOME_PATH = re.compile(
    rf"(?<![A-Za-z])[A-Za-z]:[\\/](?:{_HOME_DIRS})[\\/]|{_NOT_A_PATH_START}/(?:{_HOME_DIRS})/[A-Za-z0-9._-]+"
)

IDENTITY_KEYS = frozenset({"demographic", "patientName", "realName", "accountId"})

# Free text under a key named ``text`` is reserved for raw page dumps.
RAW_TEXT_KEY = "text"
FULL_PAGE_MARKERS = ("!doctype html", "<html")

# (kind, pattern, placeholder): what ``validate`` rejects and ``redact`` masks.
REDACTIONS = (
    ("email", EMAIL, "[EMAIL]"),
    ("phone", PHONE, "[PHONE]"),
    ("token", TOKEN, "[TOKEN]"),
    ("token", PRIVATE_KEY_BLOCK, "[TOKEN]"),
    ("personal_path", PERSONAL_PATH, "[PATH]"),
)

# Every kind ``privacy_problems`` can report. ``validate`` has a message for each.
PROBLEM_KINDS = (
    "email",
    "phone",
    "token",
    "personal_path",
    "identity",
    "raw_text",
    "full_page",
    "invalid_unicode",
)


def iter_leaves(value: Any, path: str = "") -> Iterator[tuple[str, str]]:
    """Yield ``(path, text)`` for every string leaf under ``value``."""
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from iter_leaves(item, f"{path}.{key}" if path else str(key))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from iter_leaves(item, f"{path}[{index}]")


def iter_dicts(value: Any, path: str = "") -> Iterator[tuple[str, dict[str, Any]]]:
    """Yield ``(path, mapping)`` for every object under ``value``, depth first."""
    if isinstance(value, dict):
        yield path, value
        for key, item in value.items():
            yield from iter_dicts(item, f"{path}.{key}" if path else str(key))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from iter_dicts(item, f"{path}[{index}]")


# An unpaired surrogate can come out of json.loads for an escape such as "\ud800";
# it is not a character and cannot be written as UTF-8.
_SURROGATES = re.compile("[\ud800-\udfff]")


def has_lone_surrogate(text: str) -> bool:
    """True for text that cannot be encoded as UTF-8 (an unpaired surrogate)."""
    return _SURROGATES.search(text) is not None


def sanitize(text: str) -> str:
    """Replace unpaired surrogates with U+FFFD so the text can be written."""
    return _SURROGATES.sub("\ufffd", text)


def privacy_problems(event: dict[str, Any]) -> list[tuple[str, str]]:
    """Every kind of privacy problem in ``event``, as ``(kind, path)``.

    At most one entry per kind, pointing at its first occurrence. Both the
    values and the keys of objects are checked.
    """
    found: dict[str, str] = {}

    def note(kind: str, path: str) -> None:
        found.setdefault(kind, path)

    def scan(text: str, path: str) -> None:
        for kind, pattern, _ in REDACTIONS:
            if pattern.search(text):
                note(kind, path)
        lowered = text.lower()
        if any(marker in lowered for marker in FULL_PAGE_MARKERS):
            note("full_page", path)
        if has_lone_surrogate(text):
            note("invalid_unicode", path)

    for path, mapping in iter_dicts(event):
        prefix = f"{path}." if path else ""
        if RAW_TEXT_KEY in mapping:
            note("raw_text", prefix + RAW_TEXT_KEY)
        for key in mapping:
            location = prefix + str(key)
            if key in IDENTITY_KEYS:
                note("identity", location)
            scan(str(key), location)
    for path, text in iter_leaves(event):
        scan(text, path)
    return list(found.items())
