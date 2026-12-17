"""Scan a source tree (and optionally its git history) for denied content.

Two kinds of rules:

- built-in: contact details, credentials and personal home paths;
- denylist files: one rule per line. ``#`` starts a comment, ``re:`` marks a
  regular expression, anything else is a case-insensitive literal.

A project-specific denylist names exactly what must stay private, so it
belongs outside the published tree: committing it would publish the very
terms it is meant to catch.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import NamedTuple

from . import PROG
from .privacy import EMAIL, PHONE, PRIVATE_KEY_HEADER, SOURCE_HOME_PATH, TOKEN


class Rule(NamedTuple):
    name: str
    pattern: re.Pattern[str]
    allow: tuple[str, ...] = ()  # a match ending with one of these is ignored


BUILTIN_RULES = (
    Rule("email", EMAIL, ("@example.com", "@example.org", "@example.net")),
    Rule("phone", PHONE),
    Rule("personal_path", SOURCE_HOME_PATH),
    Rule("token", TOKEN),
    Rule("private_key", PRIVATE_KEY_HEADER),
)

SKIP_DIRS = frozenset(
    {".git", ".venv", "node_modules", "__pycache__", "build", "dist", ".mypy_cache", ".pytest_cache", ".ruff_cache"}
)
BINARY_SUFFIXES = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".ico",
        ".pdf",
        ".zip",
        ".gz",
        ".tgz",
        ".tar",
        ".woff",
        ".woff2",
        ".ttf",
        ".mp4",
        ".mov",
    }
)
MAX_FILE_BYTES = 2_000_000
EXCERPT_CHARS = 120


def parse_denylist(path: Path | str) -> list[Rule]:
    """Load a denylist file into rules."""
    rules: list[Rule] = []
    for line_no, raw in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), start=1):
        rule = raw.strip()
        if not rule or rule.startswith("#"):
            continue
        name = f"{Path(path).name}:{line_no}"
        if rule.startswith("re:"):
            rules.append(Rule(name, re.compile(rule[3:].strip())))
        else:
            rules.append(Rule(name, re.compile(re.escape(rule), re.IGNORECASE)))
    return rules


def _matches(rule: Rule, line: str) -> bool:
    """True when ``line`` has a match that is not covered by the rule's allow list."""
    return any(not rule.allow or not match.group(0).endswith(rule.allow) for match in rule.pattern.finditer(line))


def _hit(name: str, text: str, **origin: object) -> dict[str, object]:
    return {**origin, "rule": name, "excerpt": text.strip()[:EXCERPT_CHARS]}


def scan_text(text: str, rules: list[Rule] | None = None, **origin: object) -> list[dict[str, object]]:
    """Return one hit per (rule, line), applying the built-in rules and ``rules``."""
    all_rules = [*BUILTIN_RULES, *(rules or [])]
    hits: list[dict[str, object]] = []
    for number, line in enumerate(text.splitlines(), start=1):
        hits += [_hit(rule.name, line, line=number, **origin) for rule in all_rules if _matches(rule, line)]
    return hits


def iter_files(root: Path, exclude: Iterable[str] = ()) -> Iterator[Path]:
    """Every file under ``root`` outside the skipped directories, in path order.

    Skipped directories are pruned while walking, not filtered afterwards, so
    a large ``.venv`` or ``node_modules`` costs nothing to skip.
    """
    skipped = SKIP_DIRS | set(exclude)
    found: list[Path] = []
    for directory, subdirs, filenames in os.walk(root):
        subdirs[:] = [name for name in subdirs if name not in skipped]
        found += [Path(directory, name) for name in filenames]
    return iter(sorted(found))


def scan_tree(
    root: Path | str, rules: list[Rule] | None = None, exclude: Iterable[str] = ()
) -> list[dict[str, object]]:
    """Scan every text file under ``root``."""
    base = Path(root)
    hits: list[dict[str, object]] = []
    for path in iter_files(base, exclude):
        try:
            if path.suffix.lower() in BINARY_SUFFIXES or path.stat().st_size > MAX_FILE_BYTES:
                continue
            data = path.read_bytes()
        except OSError:
            continue
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            continue
        if b"\0" in data[:8192]:
            continue
        hits += scan_text(text, rules, path=str(path.relative_to(base)))
    return hits


def scan_history(root: Path | str, rules: list[Rule] | None = None) -> list[dict[str, object]]:
    """Scan the diffs of every commit reachable from any ref.

    The ``git log`` output is streamed line by line: it grows with every
    change ever made, including to files that no longer exist.
    """
    command = ["git", "-C", str(root), "log", "--all", "-p", "--no-color", "--format=commit %H"]
    all_rules = [*BUILTIN_RULES, *(rules or [])]
    hits: list[dict[str, object]] = []
    commit = ""
    number = 0
    with subprocess.Popen(
        command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace"
    ) as process:
        for physical in process.stdout:
            for line in physical.splitlines():
                number += 1
                if line.startswith("commit ") and len(line) == len("commit ") + 40:
                    commit = line[len("commit ") : len("commit ") + 12]
                    continue
                hits += [
                    _hit(rule.name, line, commit=commit, line=number) for rule in all_rules if _matches(rule, line)
                ]
        stderr = process.stderr.read()
        if process.wait() != 0:
            raise RuntimeError(f"git log failed: {stderr.strip()}")
    return hits


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog=f"{PROG} leak-scan", description="Scan a tree for denied content")
    parser.add_argument("root", type=Path)
    parser.add_argument("--denylist", type=Path, action="append", default=[], help="Denylist file; can be repeated")
    parser.add_argument(
        "--exclude", action="append", default=[], metavar="DIR", help="Extra directory name to skip; can be repeated"
    )
    parser.add_argument("--history", action="store_true", help="Also scan the diffs of every commit")
    args = parser.parse_args(argv)
    rules: list[Rule] = []
    for denylist in args.denylist:
        rules += parse_denylist(denylist)
    hits = scan_tree(args.root, rules, args.exclude)
    history_hits = scan_history(args.root, rules) if args.history else []
    result = {"root": str(args.root), "hits": hits, "historyHits": history_hits, "clean": not hits and not history_hits}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["clean"] else 1
