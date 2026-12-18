"""Scan a source tree (and optionally its git history) for denied content.

Two kinds of rules:

- built-in: contact details, credentials and personal home paths;
- denylist files: one rule per line. ``#`` starts a comment, ``re:`` marks a
  regular expression, anything else is a case-insensitive literal.

A project-specific denylist names exactly what must stay private, so it
belongs outside the published tree: committing it would publish the very
terms it is meant to catch.

The result is clean only when every file was read as text. Anything else --
a binary file, a file in another encoding, a file over the size limit, an
unreadable path, a nested repository, a binary diff -- is listed under
``notScanned`` with a reason. Binary files and diffs are listed rather than
read: whether an image or a PDF carries something private is for a person to
judge. Matches are masked in the excerpts, so the output never repeats what
it found.
"""

from __future__ import annotations

import argparse
import os
import re
import stat
import subprocess
import tempfile
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any, NamedTuple

from . import PROG
from .common import emit_json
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

# git reads its location from the environment, and a partial clone would fetch
# missing objects from the remote. The scan must look at exactly the tree it
# was pointed at, and must not touch the network.
_GIT_LOCATION_KEYS = frozenset(
    {"GIT_DIR", "GIT_WORK_TREE", "GIT_OBJECT_DIRECTORY", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_NAMESPACE"}
)
_GIT_OFFLINE = {"GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"}

_COMMIT_LINE = re.compile(r"commit ([0-9a-f]{40,64})\Z")
_HUNK_LINE = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_BINARY_LINE = re.compile(r"Binary files (.*) and (.*) differ\Z")


def parse_denylist(path: Path | str) -> list[Rule]:
    """Load a denylist file into rules."""
    rules: list[Rule] = []
    for line_no, raw in enumerate(Path(path).read_text(encoding="utf-8-sig").splitlines(), start=1):
        rule = raw.strip()
        if not rule or rule.startswith("#"):
            continue
        name = f"{Path(path).name}:{line_no}"
        try:
            pattern = (
                re.compile(rule[3:].strip()) if rule.startswith("re:") else re.compile(re.escape(rule), re.IGNORECASE)
            )
        except re.error as error:
            raise ValueError(f"{path}:{line_no}: invalid regex: {error}") from error
        rules.append(Rule(name, pattern))
    return rules


def _counted(rule: Rule, match: re.Match[str]) -> bool:
    """True when a match is not covered by the rule's allow list, compared without regard to case."""
    return not rule.allow or not match.group(0).lower().endswith(rule.allow)


def _mask(text: str, all_rules: list[Rule]) -> str:
    for rule in all_rules:
        text = rule.pattern.sub(f"[{rule.name}]", text)
    return text


def _hits(text: str, all_rules: list[Rule], **origin: object) -> list[dict[str, object]]:
    """One hit per rule ``text`` matches.

    The excerpt is a window around the first match with every match masked, so
    the output never repeats what it found, including on CI logs. A match far
    to the right of a long line would not show in the head of the line.
    """
    names: list[str] = []
    starts: list[int] = []
    for rule in all_rules:
        counted = [match for match in rule.pattern.finditer(text) if _counted(rule, match)]
        if counted:
            names.append(rule.name)
            starts += [match.start() for match in counted]
    if not names:
        return []
    first = min(starts)
    # No match starts before ``first``, so masking the two halves separately
    # never cuts one in half.
    excerpt = _mask(text[:first], all_rules)[-EXCERPT_CHARS // 2 :] + _mask(text[first:], all_rules)
    return [{**origin, "rule": name, "excerpt": excerpt.strip()[:EXCERPT_CHARS]} for name in names]


def scan_text(text: str, rules: list[Rule] | None = None, **origin: object) -> list[dict[str, object]]:
    """Return one hit per (rule, line), applying the built-in rules and ``rules``."""
    all_rules = [*BUILTIN_RULES, *(rules or [])]
    hits: list[dict[str, object]] = []
    # Only "\n" ends a line. splitlines() would also split on form feeds and
    # other exotic separators, and the numbers would not match an editor's.
    for number, line in enumerate(text.split("\n"), start=1):
        hits += _hits(line.rstrip("\r"), all_rules, line=number, **origin)
    return hits


def iter_files(
    root: Path, exclude: Iterable[str] = (), problems: list[tuple[str, str]] | None = None
) -> Iterator[Path]:
    """Every file under ``root`` outside the skipped directories, in path order.

    Skipped directories are pruned while walking, not filtered afterwards, so
    a large ``.venv`` or ``node_modules`` costs nothing to skip. Two things are
    recorded in ``problems`` as ``(reason, path)`` instead of being passed over
    in silence: a directory that cannot be listed, and a nested repository,
    whose history the outer repository does not hold.
    """

    def note(reason: str, path: Path | str) -> None:
        if problems is not None:
            problems.append((reason, str(path)))

    def unreadable(error: OSError) -> None:
        note(f"unreadable: {error.strerror or type(error).__name__}", error.filename or root)

    skipped = SKIP_DIRS | set(exclude)
    found: list[Path] = []
    for directory, subdirs, filenames in os.walk(root, onerror=unreadable):
        kept: list[str] = []
        for name in subdirs:
            if name == ".git" and Path(directory) != root:
                note("nested repository", Path(directory, name))
            elif name not in skipped:
                kept.append(name)
        subdirs[:] = kept
        for name in filenames:
            if name == ".git" and Path(directory) != root:
                note("nested repository", Path(directory, name))
            else:
                found.append(Path(directory, name))
    return iter(sorted(found))


def _relative(path: str, base: Path) -> str:
    try:
        return str(Path(path).relative_to(base))
    except ValueError:
        return path


def scan_tree(root: Path | str, rules: list[Rule] | None = None, exclude: Iterable[str] = ()) -> dict[str, Any]:
    """Scan every file under ``root``.

    Returns ``hits`` and the files ``notScanned``, each with a reason: those
    were not read, so they are clean only once the list is empty.
    """
    base = Path(root)
    if not base.is_dir():
        raise ValueError(f"not a directory: {base}")
    problems: list[tuple[str, str]] = []
    hits: list[dict[str, object]] = []
    not_scanned: list[dict[str, str]] = []
    for path in iter_files(base, exclude, problems):
        relative = str(path.relative_to(base))
        try:
            # lstat does not follow links: a FIFO or a device is never opened,
            # however it is named.
            mode = path.lstat().st_mode
            if stat.S_ISLNK(mode):
                # git publishes a link's target as its content, so that text is scanned.
                hits += scan_text(os.readlink(path), rules, path=relative)
                continue
            if not stat.S_ISREG(mode):
                continue
            with path.open("rb") as handle:
                data = handle.read(MAX_FILE_BYTES + 1)
        except OSError as error:
            not_scanned.append({"path": relative, "reason": f"unreadable: {error.strerror or type(error).__name__}"})
            continue
        if len(data) > MAX_FILE_BYTES:
            not_scanned.append({"path": relative, "reason": "too_large"})
        elif path.suffix.lower() in BINARY_SUFFIXES or b"\0" in data[:8192]:
            not_scanned.append({"path": relative, "reason": "binary"})
        else:
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                not_scanned.append({"path": relative, "reason": "undecodable"})
            else:
                hits += scan_text(text, rules, path=relative)
    not_scanned += [{"path": _relative(path, base), "reason": reason} for reason, path in problems]
    return {"hits": hits, "notScanned": not_scanned}


def _side(line: str) -> str | None:
    """The file a ``---`` or ``+++`` header names: ``None`` where a new or deleted file has none."""
    # A name with a space in it is followed by a tab.
    name = line[4:].rstrip("\t")
    return None if name == "/dev/null" else name[2:]


def scan_history(root: Path | str, rules: list[Rule] | None = None) -> dict[str, Any]:
    """Scan the message and the diff of every commit reachable from any ref.

    The ``git log`` output is streamed line by line: it grows with every
    change ever made, including to files that no longer exist and to lines
    later deleted. A hit names the commit, the file as it stood there
    (``null`` outside file content) and the line inside that file. Binary
    diffs cannot be read as text; they are listed under ``notScanned``.
    """
    command = [
        "git",
        "-C",
        str(root),
        "-c",
        "core.quotePath=false",  # a non-ASCII file name stays readable
        "-c",
        "i18n.logOutputEncoding=utf-8",  # a repository may be configured to log in another encoding
        "log",
        "--all",
        "-p",
        "-m",
        "--no-color",
        "--no-ext-diff",
        "--no-textconv",
        "--src-prefix=a/",
        "--dst-prefix=b/",
        "--format=commit %H%n%B",
    ]
    environment = {key: value for key, value in os.environ.items() if key not in _GIT_LOCATION_KEYS}
    environment.update(_GIT_OFFLINE)
    all_rules = [*BUILTIN_RULES, *(rules or [])]
    hits: list[dict[str, object]] = []
    not_scanned: list[dict[str, object]] = []
    commit = ""
    message_line = 0  # line inside the commit message; 0 once its diff has begun
    in_diff = False
    removed: tuple[str | None, int] = (None, 0)  # (file, line) of the next removed line
    added: tuple[str | None, int] = (None, 0)  # (file, line) of the next added line
    left = (0, 0)  # lines the current hunk still has to show on each side
    # stderr goes to a file: reading it only after stdout would deadlock as
    # soon as git writes more than a pipe buffer of warnings. stdout is split
    # on "\n" alone, as git and an editor count lines.
    with (
        tempfile.TemporaryFile() as errors,
        subprocess.Popen(command, stdout=subprocess.PIPE, stderr=errors, env=environment) as process,
    ):
        for raw in process.stdout:
            line = raw.decode("utf-8", "replace").rstrip("\n")
            header = _COMMIT_LINE.fullmatch(line)
            if header is not None:
                commit = header.group(1)[:12]
                message_line, in_diff, left = 0, False, (0, 0)
                removed = added = (None, 0)
                continue
            if left != (0, 0):
                old_left, new_left = left
                if line.startswith("\\"):  # "\ No newline at end of file"
                    continue
                if line.startswith("+") and new_left:
                    left = (old_left, new_left - 1)
                    hits += _hits(line[1:], all_rules, commit=commit, path=added[0], line=added[1])
                    added = (added[0], added[1] + 1)
                elif line.startswith("-") and old_left:
                    left = (old_left - 1, new_left)
                    hits += _hits(line[1:], all_rules, commit=commit, path=removed[0], line=removed[1])
                    removed = (removed[0], removed[1] + 1)
                else:  # a context line, which some git versions print empty
                    left = (max(old_left - 1, 0), max(new_left - 1, 0))
                    where = added if added[0] is not None else removed
                    hits += _hits(line[1:], all_rules, commit=commit, path=where[0], line=where[1])
                    removed = (removed[0], removed[1] + 1)
                    added = (added[0], added[1] + 1)
                continue
            hunk = _HUNK_LINE.match(line)
            binary = _BINARY_LINE.fullmatch(line)
            if not in_diff:
                if line.startswith("diff --git "):
                    in_diff = True
                    removed = added = (None, 0)
                else:
                    message_line += 1
                    hits += _hits(line, all_rules, commit=commit, path=None, line=message_line)
                    continue
            elif line.startswith("--- "):
                removed = (_side(line), removed[1])
                continue
            elif line.startswith("+++ "):
                added = (_side(line), added[1])
                continue
            elif hunk is not None:
                removed = (removed[0], int(hunk.group(1)))
                added = (added[0], int(hunk.group(3)))
                left = (int(hunk.group(2) or 1), int(hunk.group(4) or 1))
                # What follows "@@" is a line of the file: the one git names the hunk by.
                hits += _hits(line[hunk.end() :], all_rules, commit=commit, path=added[0], line=None)
                continue
            elif binary is not None:
                # A binary file has no ``---`` or ``+++`` header: its name is on this line.
                old, new = binary.group(1), binary.group(2)
                not_scanned.append(
                    {
                        "commit": commit,
                        "path": (new if new != "/dev/null" else old)[2:],
                        "reason": "binary diff",
                        "excerpt": _mask(line, all_rules),
                    }
                )
            elif line.startswith("diff --git "):
                removed = added = (None, 0)
            # Everything else around a hunk still carries file names, so it is scanned too.
            hits += _hits(line, all_rules, commit=commit, path=None, line=None)
        errors.seek(0)
        message = errors.read().decode("utf-8", "replace").strip()
        if process.wait() != 0:
            raise ValueError(f"git log failed in {root}: {message}")
    return {"hits": hits, "notScanned": not_scanned}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog=f"{PROG} leak-scan", description="Scan a tree for denied content")
    parser.add_argument("root", type=Path)
    parser.add_argument("--denylist", type=Path, action="append", default=[], help="Denylist file; can be repeated")
    parser.add_argument(
        "--exclude", action="append", default=[], metavar="DIR", help="Extra directory name to skip; can be repeated"
    )
    parser.add_argument("--history", action="store_true", help="Also scan the message and the diff of every commit")
    args = parser.parse_args(argv)
    rules: list[Rule] = []
    for denylist in args.denylist:
        rules += parse_denylist(denylist)
    tree = scan_tree(args.root, rules, args.exclude)
    history = scan_history(args.root, rules) if args.history else {"hits": [], "notScanned": []}
    result = {
        "root": str(args.root),
        "hits": tree["hits"],
        "historyHits": history["hits"],
        "notScanned": [*tree["notScanned"], *history["notScanned"]],
    }
    result["clean"] = not result["hits"] and not result["historyHits"] and not result["notScanned"]
    emit_json(result, indent=2)
    return 0 if result["clean"] else 1
