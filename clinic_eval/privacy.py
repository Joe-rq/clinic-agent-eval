"""What must not appear in a trace, defined once.

``validate`` rejects what these rules find and ``redact`` removes or masks it.
They share this module so that "validate rejects it" always means "redact can
clean it". ``leak-scan`` applies the contact and token rules to source trees,
with a narrower path rule of its own.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
PHONE = re.compile(r"(?<!\d)(?:\+?86[- ]?)?1[3-9]\d{9}(?!\d)")
TOKEN = re.compile(r"(?:sk-[A-Za-z0-9]{16,}|Bearer\s+[A-Za-z0-9._-]+|Cookie\s*:\s*[^\n]+)", re.IGNORECASE)

_PEM_BEGIN = r"-----BEGIN [A-Z ]*PRIVATE KEY-----"
_PEM_END = r"-----END [A-Z ]*PRIVATE KEY-----"
# The whole block, so that redaction removes the key material and not just its header.
PRIVATE_KEY_BLOCK = re.compile(rf"{_PEM_BEGIN}.*?(?:{_PEM_END}|\Z)", re.DOTALL)
# Line-level form for scanners that work one line at a time.
PRIVATE_KEY_HEADER = re.compile(_PEM_BEGIN)

ACCOUNT_ID = re.compile(r"\bID[：:]\s*[A-Za-z0-9_-]{4,}\b")

_HOME_DIRS = "Users|home"
_MACHINE_DIRS = "Users|home|tmp|var|etc|opt|srv|mnt|media"
# Trace rule: any drive path, UNC path or machine-specific directory. A trace
# must stay portable and anonymous.
PERSONAL_PATH = re.compile(
    rf"(?<![A-Za-z])[A-Za-z]:[\\/][^\s\"']+|\\\\[^\s\"']+|(?<!:)\/(?:{_MACHINE_DIRS})\/[^\s\"']+"
)
# Source-tree rule is narrower: documentation legitimately mentions system
# directories such as ``/etc``.
SOURCE_HOME_PATH = re.compile(rf"(?<![A-Za-z])[A-Za-z]:[\\/](?:{_HOME_DIRS})[\\/]|/(?:{_HOME_DIRS})/[A-Za-z0-9._-]+")

IDENTITY_KEYS = frozenset({"demographic", "patientName", "realName", "accountId"})

# Free text under a key named ``text`` is reserved for raw page dumps.
RAW_TEXT_KEY = "text"
FULL_PAGE_MARKERS = ("<!doctype html", "<html>")

CONTACT_RULES = (
    ("email", EMAIL),
    ("phone", PHONE),
    ("token", TOKEN),
    ("token", PRIVATE_KEY_BLOCK),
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


def privacy_problems(event: dict[str, Any]) -> list[tuple[str, str]]:
    """Every kind of privacy problem in ``event``, as ``(kind, path)``.

    At most one entry per kind, pointing at its first occurrence. Kinds:
    ``email``, ``phone``, ``token``, ``identity``, ``full_page``, ``raw_text``
    and ``personal_path``.
    """
    found: dict[str, str] = {}

    def note(kind: str, path: str) -> None:
        found.setdefault(kind, path)

    for path, mapping in iter_dicts(event):
        prefix = f"{path}." if path else ""
        if RAW_TEXT_KEY in mapping:
            note("raw_text", prefix + RAW_TEXT_KEY)
        for key, item in mapping.items():
            if key in IDENTITY_KEYS and item not in (None, "", []):
                note("identity", prefix + key)
    for path, text in iter_leaves(event):
        for kind, pattern in CONTACT_RULES:
            if pattern.search(text):
                note(kind, path)
        lowered = text.lower()
        if any(marker in lowered for marker in FULL_PAGE_MARKERS):
            note("full_page", path)
        if PERSONAL_PATH.search(text):
            note("personal_path", path)
    return list(found.items())
