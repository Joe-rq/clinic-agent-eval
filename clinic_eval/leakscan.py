"""Scan a source tree (and optionally its git history) for denied content.

Two kinds of rules:

- built-in: contact details, tokens and personal absolute paths;
- denylist files: one rule per line. ``#`` starts a comment, ``re:`` marks a
  regular expression, anything else is a case-insensitive literal.

A project-specific denylist names exactly what must stay private, so it
belongs outside the published tree: committing it would publish the very
terms it is meant to catch.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
from collections.abc import Iterator
from pathlib import Path

Rule = tuple[str, re.Pattern[str]]

BUILTIN_RULES: tuple[Rule, ...] = (
    ("email", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")),
    ("personal_path", re.compile(r"(?<![A-Za-z])[A-Za-z]:[\\/](?:Users|home)[\\/]|/(?:Users|home)/[A-Za-z0-9._-]+")),
    ("token", re.compile(r"sk-[A-Za-z0-9]{16,}|Bearer\s+[A-Za-z0-9._-]{16,}|-----BEGIN [A-Z ]*PRIVATE KEY-----")),
)

EMAIL_ALLOWLIST = ("@example.com", "@example.org", "@example.net", "@example")

SKIP_DIRS = frozenset(
    {".git", ".venv", "node_modules", "__pycache__", "runs", "build", "dist", ".mypy_cache", ".pytest_cache"}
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
    """Load a denylist file into ``(name, pattern)`` rules."""
    rules: list[Rule] = []
    for line_no, raw in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), start=1):
        rule = raw.strip()
        if not rule or rule.startswith("#"):
            continue
        name = f"{Path(path).name}:{line_no}"
        if rule.startswith("re:"):
            rules.append((name, re.compile(rule[3:].strip())))
        else:
            rules.append((name, re.compile(re.escape(rule), re.IGNORECASE)))
    return rules


def _builtin_hits(line: str) -> list[str]:
    names = []
    for name, pattern in BUILTIN_RULES:
        for match in pattern.finditer(line):
            if name == "email" and match.group(0).endswith(EMAIL_ALLOWLIST):
                continue
            names.append(name)
            break
    return names


def _line_hits(line: str, rules: list[Rule]) -> list[str]:
    """Return the names of every rule the line matches."""
    return _builtin_hits(line) + [name for name, pattern in rules if pattern.search(line)]


def scan_text(text: str, rules: list[Rule]) -> list[dict[str, object]]:
    """Return one hit per (rule, line)."""
    hits: list[dict[str, object]] = []
    for number, line in enumerate(text.splitlines(), start=1):
        for name in _line_hits(line, rules):
            hits.append({"rule": name, "line": number, "excerpt": line.strip()[:EXCERPT_CHARS]})
    return hits


def _is_binary(path: Path) -> bool:
    if path.suffix.lower() in BINARY_SUFFIXES:
        return True
    try:
        with path.open("rb") as handle:
            return b"\0" in handle.read(8192)
    except OSError:
        return True


def iter_files(root: Path) -> Iterator[Path]:
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        if any(part in SKIP_DIRS for part in path.relative_to(root).parts):
            continue
        yield path


def scan_tree(root: Path | str, rules: list[Rule] | None = None) -> list[dict[str, object]]:
    """Scan every text file under ``root``."""
    rules = rules or []
    base = Path(root)
    hits: list[dict[str, object]] = []
    for path in iter_files(base):
        try:
            if path.stat().st_size > MAX_FILE_BYTES or _is_binary(path):
                continue
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        hits += [{"path": str(path.relative_to(base)), **hit} for hit in scan_text(text, rules)]
    return hits


def scan_history(root: Path | str, rules: list[Rule] | None = None) -> list[dict[str, object]]:
    """Scan the diffs of every commit reachable from any ref."""
    result = subprocess.run(
        ["git", "-C", str(root), "log", "--all", "-p", "--no-color", "--format=commit %H"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(f"git log failed: {result.stderr.strip()}")
    hits: list[dict[str, object]] = []
    commit = ""
    for number, line in enumerate(result.stdout.splitlines(), start=1):
        if line.startswith("commit ") and len(line) == len("commit ") + 40:
            commit = line[len("commit ") : len("commit ") + 12]
            continue
        for name in _line_hits(line, rules or []):
            hits.append({"commit": commit, "line": number, "rule": name, "excerpt": line.strip()[:EXCERPT_CHARS]})
    return hits


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="clinic-eval leak-scan", description="Scan a tree for denied content")
    parser.add_argument("root", type=Path)
    parser.add_argument("--denylist", type=Path, action="append", default=[], help="Denylist file; can be repeated")
    parser.add_argument("--history", action="store_true", help="Also scan the diffs of every commit")
    args = parser.parse_args(argv)
    rules: list[Rule] = []
    for denylist in args.denylist:
        rules += parse_denylist(denylist)
    hits = scan_tree(args.root, rules)
    history_hits = scan_history(args.root, rules) if args.history else []
    result = {
        "root": str(args.root),
        "hits": hits,
        "historyHits": history_hits,
        "clean": not hits and not history_hits,
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["clean"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
