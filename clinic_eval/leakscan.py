"""Scan a source tree (and optionally its git history) for denied content.

Two kinds of rules:

- built-in: contact details, credentials and personal home paths;
- denylist files: one rule per line. ``#`` starts a comment, ``re:`` marks a
  regular expression, anything else is a case-insensitive literal.

A project-specific denylist names exactly what must stay private, so it
belongs outside the published tree: committing it would publish the very
terms it is meant to catch.

The result is clean only when everything was read as text. Anything else --
a binary file, a file in another encoding, a file over the size limit, an
unreadable path, a nested repository, a binary diff, an undecodable line of
history -- is listed under ``notScanned`` with a reason. Binary files and
diffs are listed rather than read: whether an image or a PDF carries
something private is for a person to judge. Matches are masked in every
excerpt and path in the output, so the report never repeats what it found.
"""

from __future__ import annotations

import argparse
import json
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
from .privacy import (
    EMAIL,
    MAX_MASK_PASSES,
    PHONE,
    PRIVATE_KEY_END,
    PRIVATE_KEY_LINE,
    SOURCE_HOME_PATH,
    TOKEN,
    cookie_pair_list_name,
    cookie_value_has_content,
    has_lone_surrogate,
    is_cookie_field,
)


class Rule(NamedTuple):
    name: str
    pattern: re.Pattern[str]
    allow: tuple[str, ...] = ()  # a match ending with one of these is ignored


BUILTIN_RULES = (
    Rule("email", EMAIL, ("@example.com", "@example.org", "@example.net")),
    Rule("phone", PHONE),
    Rule("personal_path", SOURCE_HOME_PATH),
    Rule("token", TOKEN),
    Rule("private_key", PRIVATE_KEY_LINE),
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
# Configuration passed through the environment could change what ``git log``
# shows (``log.showRoot=false`` hides the root commit, say).
_GIT_CONFIG_ENV = frozenset({"GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS"})
# Git translates its own messages; the diff parser knows the English wording
# for binary files, and must keep seeing it whatever the caller's locale is.
_GIT_LOCALE = {"LC_ALL": "C", "LANG": "C", "LC_MESSAGES": "C"}


def _clean_environment() -> dict[str, str]:
    return {
        key: value
        for key, value in os.environ.items()
        if key not in _GIT_LOCATION_KEYS
        and key not in _GIT_CONFIG_ENV
        and not key.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))
    }


# Each commit header starts with a control character that no message line
# begins with, so a message that quotes a patch can never look like a header.
_COMMIT_LINE = re.compile("\x01([0-9a-f]{40,64})\\Z")
_DIFF_COMMIT_LINE = re.compile("\x01([0-9a-f]{40,64})(?: ([0-9a-f ]*))?\\Z")
_HUNK_LINE = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_BINARY_LINE = re.compile(r"Binary files (.*) and (.*) differ\Z")


def parse_denylist(path: Path | str) -> list[Rule]:
    """Load a denylist file into rules.

    A rule is named by its line number only, never after the file: a denylist
    is named after what it hunts, and a rule's name is printed with every hit.
    """
    rules: list[Rule] = []
    for line_no, raw in enumerate(Path(path).read_text(encoding="utf-8-sig").splitlines(), start=1):
        rule = raw.strip()
        if not rule or rule.startswith("#"):
            continue
        if rule.startswith("re:"):
            expression = rule[3:].strip()
            if not expression:
                raise ValueError(f"line {line_no}: empty regex")
            try:
                pattern = re.compile(expression)
            except (re.error, OverflowError):
                # The engine's message can quote the expression, and the
                # expression is what the rule was hiding.
                raise ValueError(f"line {line_no}: invalid regex") from None
            if pattern.match("") is not None:
                raise ValueError(f"line {line_no}: regex matches the empty string")
        else:
            pattern = re.compile(re.escape(rule), re.IGNORECASE)
        rules.append(Rule(f"rule-{line_no}", pattern))
    return rules


def _counted(rule: Rule, match: re.Match[str]) -> bool:
    """True when a match is not covered by the rule's allow list, compared without regard to case."""
    return not rule.allow or not match.group(0).lower().endswith(rule.allow)


def _rule_matches(rule: Rule, text: str) -> list[re.Match[str]]:
    """All matches of a rule on one text; a match of the empty string is a broken rule."""
    found: list[re.Match[str]] = []
    for match in rule.pattern.finditer(text):
        if match.end() == match.start():
            raise ValueError(f"rule {rule.name} matches the empty string")
        found.append(match)
    return found


def _mask_spans(text: str, all_rules: list[Rule]) -> tuple[str, int | None]:
    """Replace every match of every rule by ``[rule]``, until none is left.

    Matches are found on the whole text and only then merged, so a rule whose
    match depends on what comes before it (a lookbehind, say) is never
    defeated by an earlier replacement; a replacement that creates a new match
    is masked in the next pass. Also returns where the first match started.
    """
    first: int | None = None
    core = [rule for rule in all_rules if rule in BUILTIN_RULES]
    for pass_number in range(MAX_MASK_PASSES):
        # The first pass applies every rule to the original text. Later passes
        # re-check only the built-in rules: a replacement can expose a new
        # match (an email glued to a path), while a denylist rule must never
        # match the placeholders it produced itself (a rule for ``rule`` would).
        active = all_rules if pass_number == 0 else core
        matches = sorted(
            ((match.start(), match.end(), rule.name) for rule in active for match in _rule_matches(rule, text)),
            key=lambda item: (item[0], -item[1]),
        )
        if not matches:
            return text, first
        merged: list[tuple[int, int, str]] = []
        for start, end, name in matches:
            if merged and start < merged[-1][1]:
                last_start, last_end, last_name = merged[-1]
                merged[-1] = (
                    last_start,
                    max(last_end, end),
                    name if end - start > last_end - last_start else last_name,
                )
            else:
                merged.append((start, end, name))
        if first is None:
            first = merged[0][0]
        parts: list[str] = []
        position = 0
        for start, end, name in merged:
            parts.append(text[position:start])
            parts.append(f"[{name}]")
            position = end
        parts.append(text[position:])
        text = "".join(parts)
    raise ValueError("line could not be fully masked")


def _mask(text: str, all_rules: list[Rule]) -> str:
    return _mask_spans(text, all_rules)[0]


def _mask_path(text: str, all_rules: list[Rule]) -> str:
    """Mask a path whole and one component at a time.

    A rule written for a full path (``a/b``) needs the whole text; a rule
    anchored to a single name (``^secret-dir$``) only matches a component.
    """
    whole = _mask(text, all_rules)
    return "/".join(_mask(part, all_rules) for part in whole.split("/"))


_MACHINE_HASH_FIELD = re.compile(r'("hash"\s*:\s*")([0-9a-f]{64})(")')


def _machine_hash_spans(text: str) -> list[tuple[int, int]]:
    return [(match.start(2), match.end(2)) for match in _MACHINE_HASH_FIELD.finditer(text)]


def _hits(text: str, all_rules: list[Rule], **origin: object) -> list[dict[str, object]]:
    """One hit per rule ``text`` matches.

    The excerpt is a window around the first match with every match masked, so
    the output never repeats what it found, including on CI logs. A match far
    to the right of a long line would not show in the head of the line.
    """
    hash_spans = _machine_hash_spans(text)

    def matches_for(rule: Rule) -> list[re.Match[str]]:
        matches = _rule_matches(rule, text)
        if rule not in BUILTIN_RULES:
            return matches
        # A valid 64-hex ``hash`` field is a machine digest: its digits are not a
        # phone number. Only the built-in free-text rules are exempt; a denylist
        # rule can still forbid a digest that matches a private term.
        return [
            match
            for match in matches
            if not any(start <= match.start() and match.end() <= end for start, end in hash_spans)
        ]

    names = [rule.name for rule in all_rules if any(_counted(rule, match) for match in matches_for(rule))]
    if not names:
        return []
    masked, first = _mask_spans(text, all_rules)
    start = max(0, (first or 0) - EXCERPT_CHARS // 2)
    excerpt = masked[start:][:EXCERPT_CHARS].strip()
    return [{**origin, "rule": name, "excerpt": excerpt} for name in names]


def scan_text(text: str, rules: list[Rule] | None = None, **origin: object) -> list[dict[str, object]]:
    """Return one hit per (rule, line), applying the built-in rules and ``rules``."""
    all_rules = [*BUILTIN_RULES, *(rules or [])]
    hits: list[dict[str, object]] = []
    if text.startswith("\ufeff"):
        text = text[1:]
    # Only "\n" ends a line. splitlines() would also split on form feeds and
    # other exotic separators, and the numbers would not match an editor's.
    in_pem = False
    for number, line in enumerate(text.split("\n"), start=1):
        line = line.rstrip("\r")
        if in_pem:
            # Inside a key block the body is key material: nothing of it is shown.
            for hit in _hits(line, all_rules, line=number, **origin):
                hits.append({**hit, "excerpt": "[private_key]"})
            if PRIVATE_KEY_END.search(line):
                in_pem = False
            continue
        hits += _hits(line, all_rules, line=number, **origin)
        if PRIVATE_KEY_LINE.search(line) and not PRIVATE_KEY_END.search(line):
            in_pem = True
    return hits


class _JsonObject(list):
    """A JSON object as ordered ``(key, value)`` pairs, so duplicate keys keep their relation."""


_BAD_DOCUMENT = object()


def _parse_json_document(document: str) -> object:
    try:
        return json.loads(
            document,
            object_pairs_hook=lambda pairs: _JsonObject(pairs),
            parse_float=str,
            parse_int=str,
        )
    except (ValueError, RecursionError):
        return _BAD_DOCUMENT


def _json_pair_dict_cookie(value: _JsonObject) -> bool:
    if not any(key == "value" for key, _ in value):
        return False
    for name_key in ("name", "key"):
        for key, child in value:
            if key == name_key and is_cookie_field(child):
                return True
    return False


def _text_leaves(value: Any, out: list[str]) -> None:
    if isinstance(value, str):
        out.append(value.encode("utf-8", "replace").decode("utf-8"))
    elif isinstance(value, _JsonObject):
        for key, child in value:
            out.append(str(key))
            _text_leaves(child, out)
    elif isinstance(value, list):
        for child in value:
            _text_leaves(child, out)


def _cookie_content(value: Any) -> bool:
    """cookie_value_has_content for parsed JSON, where objects are _JsonObject pairs."""
    if isinstance(value, _JsonObject):
        return any(_cookie_content(child) for _, child in value)
    if isinstance(value, list):
        return any(_cookie_content(child) for child in value)
    return cookie_value_has_content(value)


def _scan_decoded_pieces(
    pieces: list[tuple[int | None, str]], rules: list[Rule], **origin: object
) -> list[dict[str, object]]:
    """Scan decoded strings line by line; JSON excerpts use a fixed placeholder."""
    hits: list[dict[str, object]] = []
    in_pem = False
    for line_no, piece in pieces:
        for line in piece.split("\n"):
            line = line.lstrip("\ufeff").rstrip("\r")
            if in_pem:
                for hit in _hits(line, rules, line=line_no, **origin):
                    hits.append({**hit, "excerpt": "[private_key]"})
                if PRIVATE_KEY_END.search(line):
                    in_pem = False
                continue
            for hit in _hits(line, rules, line=line_no, **origin):
                hits.append({**hit, "excerpt": "[json]"})
            if PRIVATE_KEY_LINE.search(line) and not PRIVATE_KEY_END.search(line):
                in_pem = True
    return hits


def _scan_json_record(
    document: str, line_no: int | None, all_rules: list[Rule], **origin: object
) -> list[dict[str, object]] | None:
    """Scan one parsed JSON value, preserving duplicate keys and separating cookie contexts.

    Structured Cookie / Set-Cookie fields produce a direct ``token`` finding
    with a fixed ``[json]`` excerpt (never a text window around the value);
    their leaves are still offered to external denylist rules but not to the
    built-in free-text rules. Sibling fields are scanned normally.
    """
    if not document.strip():
        return None
    value = _parse_json_document(document)
    if value is _BAD_DOCUMENT:
        return None
    normal_pieces: list[tuple[int | None, str]] = []
    restricted_pieces: list[tuple[int | None, str]] = []
    fixed_hits: list[dict[str, object]] = []

    def token_hit() -> None:
        fixed_hits.append({**origin, "line": line_no, "rule": "token", "excerpt": "[json]"})

    def restricted(value_item: Any) -> None:
        leaves: list[str] = []
        _text_leaves(value_item, leaves)
        restricted_pieces.extend((line_no, leaf) for leaf in leaves)

    def walk(item: Any) -> None:
        if isinstance(item, str):
            normal_pieces.append((line_no, item.encode("utf-8", "replace").decode("utf-8")))
        elif isinstance(item, _JsonObject):
            pair_cookie = _json_pair_dict_cookie(item)
            for key, child in item:
                normal_pieces.append((line_no, str(key)))
                if is_cookie_field(key):
                    if _cookie_content(child):
                        token_hit()
                    restricted(child)
                    continue
                if key == "hash" and isinstance(child, str) and re.fullmatch(r"[0-9a-f]{64}", child):
                    restricted_pieces.append((line_no, child))
                    continue
                if pair_cookie and key == "value":
                    if _cookie_content(child):
                        token_hit()
                    restricted(child)
                    continue
                walk(child)
        elif isinstance(item, list):
            if cookie_pair_list_name(item) is not None:
                normal_pieces.append((line_no, item[0]))
                if _cookie_content(item[1]):
                    token_hit()
                restricted(item[1])
                for extra in item[2:]:
                    walk(extra)
                return
            for child in item:
                walk(child)

    walk(value)
    hits: list[dict[str, object]] = list(fixed_hits)
    hits += _scan_decoded_pieces(normal_pieces, all_rules, **origin)
    denylist_rules = [rule for rule in all_rules if rule not in BUILTIN_RULES]
    if denylist_rules:
        hits += _scan_decoded_pieces(restricted_pieces, denylist_rules, **origin)
    return hits


def _scan_json_text(text: str, suffix: str, all_rules: list[Rule], **origin: object) -> list[dict[str, object]]:
    """Scan decoded JSON or JSONL records, keeping each record's line (None for .json)."""
    if suffix == ".json":
        documents: list[tuple[int | None, str]] = [(None, text)]
    elif suffix == ".jsonl":
        documents = [(number, line.rstrip("\r")) for number, line in enumerate(text.split("\n"), start=1)]
    else:
        return []
    hits: list[dict[str, object]] = []
    for line_no, document in documents:
        found = _scan_json_record(document, line_no, all_rules, **origin)
        if found:
            hits.extend(found)
    return hits


def _scan_raw_json(text: str, all_rules: list[Rule], **origin: object) -> list[dict[str, object]]:
    """Scan raw JSON text for rules that match its syntax; excerpts are fixed placeholders.

    A raw line can hold several fields, so a window of it could show another
    field's value; the hit keeps its line number and rule but not its text.
    """
    hits: list[dict[str, object]] = []
    in_pem = False
    for number, line in enumerate(text.split("\n"), start=1):
        line = line.rstrip("\r")
        if in_pem:
            for hit in _hits(line, all_rules, line=number, **origin):
                hits.append({**hit, "excerpt": "[private_key]"})
            if PRIVATE_KEY_END.search(line):
                in_pem = False
            continue
        for hit in _hits(line, all_rules, line=number, **origin):
            hits.append({**hit, "excerpt": "[json]"})
        if PRIVATE_KEY_LINE.search(line) and not PRIVATE_KEY_END.search(line):
            in_pem = True
    return hits


def iter_files(
    root: Path, exclude: Iterable[str] = (), problems: list[tuple[str, str]] | None = None
) -> Iterator[Path]:
    """Every file under ``root`` outside the skipped directories, in path order.

    Skipped directories are pruned while walking, not filtered afterwards, so
    a large ``.venv`` or ``node_modules`` costs nothing to skip. Two things are
    recorded in ``problems`` as ``(reason, path)`` instead of being passed over
    in silence: a directory that cannot be listed, and a nested repository,
    whose history the outer repository does not hold. A link to a directory is
    returned as a file: git stores the link's target text, not its content.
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
            path = Path(directory, name)
            if name == ".git" and Path(directory) != root:
                note("nested repository", path)
            elif path.is_symlink():
                # Checked before the skip list: a link is scanned by its name
                # and its target text wherever it sits.
                found.append(path)
            elif name in skipped:
                continue
            else:
                # A directory's name is as public as a file's once committed.
                found.append(path)
                kept.append(name)
        subdirs[:] = kept
        for name in filenames:
            if name == ".git":
                # git's own: a directory in a normal clone, a file in a worktree
                if Path(directory) != root:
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
    """Scan every file under ``root``: its path, its content, a link's target.

    Returns ``hits`` and the files ``notScanned``, each with a reason: those
    were not read, so they are clean only once the list is empty.
    """
    base = Path(root)
    if not base.is_dir():
        raise ValueError("not a directory")
    all_rules = [*BUILTIN_RULES, *(rules or [])]
    problems: list[tuple[str, str]] = []
    hits: list[dict[str, object]] = []
    not_scanned: list[dict[str, str]] = []
    for path in iter_files(base, exclude, problems):
        relative = str(path.relative_to(base))
        # The names in a path are as public as its content once committed.
        hits += _hits(relative, all_rules, path=relative, line=None)
        try:
            # lstat does not follow links: a FIFO or a device is never opened,
            # however it is named.
            mode = path.lstat().st_mode
            if stat.S_ISLNK(mode):
                # git publishes a link's target as its content, so that text is scanned.
                target_text = os.readlink(path)
                if has_lone_surrogate(target_text):
                    not_scanned.append({"path": relative, "reason": "undecodable"})
                else:
                    hits += scan_text(target_text, rules, path=relative)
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
        elif path.suffix.lower() in BINARY_SUFFIXES or b"\0" in data:
            not_scanned.append({"path": relative, "reason": "binary"})
        else:
            try:
                text = data.decode("utf-8-sig")
            except UnicodeDecodeError:
                not_scanned.append({"path": relative, "reason": "undecodable"})
            else:
                suffix = path.suffix.lower()
                if suffix in (".json", ".jsonl"):
                    # Raw text (for rules that match JSON syntax) and decoded
                    # text both: the raw pass has no excerpt of its own.
                    hits += _scan_raw_json(text, all_rules, path=relative)
                    hits += _scan_json_text(text, suffix, all_rules, path=relative)
                else:
                    hits += scan_text(text, rules, path=relative)
    not_scanned += [{"path": _relative(path, base), "reason": reason} for reason, path in problems]
    for hit in hits:
        hit["path"] = _mask_path(str(hit["path"]), all_rules)
    for entry in not_scanned:
        entry["path"] = _mask_path(str(entry["path"]), all_rules)
    return {"hits": hits, "notScanned": not_scanned}


def _diff_names(line: str) -> list[str]:
    """The paths a ``diff --git`` line names, without git's a/ and b/ prefixes."""
    rest = line[len("diff --git ") :]
    if rest.startswith("a/"):
        cut = rest.rfind(" b/")
        if cut > 0:
            return list(dict.fromkeys([rest[2:cut], rest[cut + 3 :]]))
    return [rest]


def _side(line: str) -> str | None:
    """The file a ``---`` or ``+++`` header names: ``None`` where a new or deleted file has none."""
    # A name with a space in it is followed by a tab.
    name = line[4:].rstrip("\t")
    return None if name == "/dev/null" else name[2:]


def _git_command(root: Path | str, *arguments: str) -> list[str]:
    return [
        "git",
        "-C",
        str(root),
        "-c",
        "core.quotePath=false",  # a non-ASCII file name stays readable
        "-c",
        "i18n.logOutputEncoding=utf-8",  # a repository may be configured to log in another encoding
        *arguments,
    ]


def _git_lines(command: list[str], environment: dict[str, str], all_rules: list[Rule]) -> Iterator[bytes]:
    """Yield the raw lines of a git command's stdout; raise ``ValueError`` when it fails.

    stderr goes to a file: reading it only after stdout would deadlock as
    soon as git writes more than a pipe buffer of warnings. The failure
    message is masked, since git's own text can name files or paths.
    """
    with (
        tempfile.TemporaryFile() as errors,
        subprocess.Popen(command, stdout=subprocess.PIPE, stderr=errors, env=environment) as process,
    ):
        assert process.stdout is not None
        yield from process.stdout
        errors.seek(0)
        message = errors.read().decode("utf-8", "replace").strip()
        if process.wait() != 0:
            raise ValueError(f"git log failed: {_mask(message, all_rules)}")


def scan_history(root: Path | str, rules: list[Rule] | None = None) -> dict[str, Any]:
    """Scan the message and the diff of every commit reachable from any ref.

    Messages and diffs are read in two separate passes, so a message that
    quotes a patch cannot be mistaken for the patch itself. The output is
    streamed line by line: it grows with every change ever made, including to
    files that no longer exist and to lines later deleted. A hit names the
    commit, the file as it stood there (``null`` outside file content) and the
    line inside that file. Binary diffs and lines that cannot be decoded are
    listed under ``notScanned``.
    """
    environment = _clean_environment()
    environment.update(_GIT_OFFLINE)
    environment.update(_GIT_LOCALE)
    all_rules = [*BUILTIN_RULES, *(rules or [])]
    probe = subprocess.run(
        _git_command(root, "rev-parse", "--is-shallow-repository"),
        capture_output=True,
        text=True,
        env=environment,
    )
    if probe.returncode == 0 and probe.stdout.strip() == "true":
        raise ValueError("shallow clone: the history is incomplete; fetch the full history first")
    hits: list[dict[str, object]] = []
    not_scanned: list[dict[str, object]] = []
    undecodable: set[str] = set()
    commit = ""
    commit_full = ""
    parents: list[str] = []
    json_blobs_scanned: set[tuple[str, str, str]] = set()

    def decode(raw: bytes) -> str:
        raw = raw.rstrip(b"\n")
        try:
            return raw.decode("utf-8-sig").rstrip("\r")
        except UnicodeDecodeError:
            if commit not in undecodable:
                undecodable.add(commit)
                not_scanned.append({"commit": commit, "path": None, "reason": "undecodable"})
            return raw.decode("utf-8", "replace").lstrip("\ufeff").rstrip("\r")

    # Pass 1: every line of every commit message.
    messages = _git_command(root, "log", "--all", "--no-color", "--no-show-signature", "--format=\x01%H%n%B")
    message_line = 0
    message_pem = False
    for raw in _git_lines(messages, environment, all_rules):
        line = decode(raw)
        header = _COMMIT_LINE.fullmatch(line)
        if header is not None:
            commit = header.group(1)[:12]
            message_line = 0
            message_pem = False
            continue
        message_line += 1
        if message_pem:
            for hit in _hits(line, all_rules, commit=commit, path=None, line=message_line):
                hits.append({**hit, "excerpt": "[private_key]"})
            if PRIVATE_KEY_END.search(line):
                message_pem = False
            continue
        hits += _hits(line, all_rules, commit=commit, path=None, line=message_line)
        if PRIVATE_KEY_LINE.search(line) and not PRIVATE_KEY_END.search(line):
            message_pem = True

    # Pass 2: every diff line of every commit (a merge against each parent).
    diffs = _git_command(
        root,
        "log",
        "--all",
        "--root",
        "-p",
        "-m",
        "--no-color",
        "--no-show-signature",
        "--no-ext-diff",
        "--no-textconv",
        "--src-prefix=a/",
        "--dst-prefix=b/",
        "--format=\x01%H %P",
    )
    in_diff = False
    in_pem = False
    removed: tuple[str | None, int] = (None, 0)  # (file, line) of the next removed line
    added: tuple[str | None, int] = (None, 0)  # (file, line) of the next added line
    left = (0, 0)  # lines the current hunk still has to show on each side

    def scan_json_blob(path: str | None, side: str) -> list[dict[str, object]]:
        if path is None:
            return []
        suffix = Path(path).suffix.lower()
        if suffix not in (".json", ".jsonl"):
            return []
        key = (commit_full, side, path)
        if key in json_blobs_scanned:
            return []
        json_blobs_scanned.add(key)
        if side == "new":
            revisions = [commit_full]
        else:
            revisions = list(parents) if parents else ([commit_full + "^"] if commit_full else [])
        for revision in revisions:
            try:
                completed = subprocess.run(
                    _git_command(root, "show", f"{revision}:{path}"),
                    capture_output=True,
                    env=environment,
                )
            except OSError:
                continue
            if completed.returncode != 0:
                continue
            raw = completed.stdout
            if len(raw) > MAX_FILE_BYTES or b"\0" in raw:
                continue
            try:
                blob = raw.decode("utf-8-sig")
            except UnicodeDecodeError:
                continue
            found = _scan_raw_json(blob, all_rules, commit=commit, path=path)
            found += _scan_json_text(blob, suffix, all_rules, commit=commit, path=path)
            return found
        return []

    def content_hits(
        text: str, path: str | None, number: int | None, side: str | None = None
    ) -> list[dict[str, object]]:
        """Hits of one file-content line; inside a key block the excerpt is a fixed text."""
        nonlocal in_pem
        if text.startswith("\ufeff"):
            text = text[1:]
        suffix = Path(path).suffix.lower() if path else ""
        if suffix in (".json", ".jsonl"):
            raw_hits = [
                {**hit, "excerpt": "[json]"} for hit in _hits(text, all_rules, commit=commit, path=path, line=number)
            ]
            parsed = _scan_json_record(text, number, all_rules, commit=commit, path=path)
            if parsed is not None:
                return raw_hits + parsed
            if suffix == ".json" and side is not None:
                return raw_hits + scan_json_blob(path, side)
            return raw_hits
        found = _hits(text, all_rules, commit=commit, path=path, line=number)
        if in_pem:
            if PRIVATE_KEY_END.search(text):
                in_pem = False
            return [{**hit, "excerpt": "[private_key]"} for hit in found]
        if PRIVATE_KEY_LINE.search(text) and not PRIVATE_KEY_END.search(text):
            in_pem = True
        return found

    for raw in _git_lines(diffs, environment, all_rules):
        line = decode(raw)
        diff_header = _DIFF_COMMIT_LINE.fullmatch(line)
        if diff_header is not None:
            commit_full = diff_header.group(1)
            commit = commit_full[:12]
            parents = diff_header.group(2).split() if diff_header.group(2) else []
            in_diff, left = False, (0, 0)
            in_pem = False
            removed = added = (None, 0)
            continue
        if left != (0, 0):
            old_left, new_left = left
            if line.startswith("\\"):  # "\ No newline at end of file"
                continue
            if line.startswith("+") and new_left:
                left = (old_left, new_left - 1)
                hits += content_hits(line[1:], added[0], added[1], "new")
                added = (added[0], added[1] + 1)
            elif line.startswith("-") and old_left:
                left = (old_left - 1, new_left)
                hits += content_hits(line[1:], removed[0], removed[1], "old")
                removed = (removed[0], removed[1] + 1)
            else:  # a context line, which some git versions print empty
                left = (max(old_left - 1, 0), max(new_left - 1, 0))
                where = added if added[0] is not None else removed
                hits += content_hits(line[1:], where[0], where[1], "new" if added[0] is not None else "old")
                removed = (removed[0], removed[1] + 1)
                added = (added[0], added[1] + 1)
            continue
        hunk = _HUNK_LINE.match(line)
        binary = _BINARY_LINE.fullmatch(line)
        if line.startswith("diff --git "):
            in_diff = True
            in_pem = False
            removed = added = (None, 0)
            # The bare names, as scan_tree sees them; the raw line is not echoed:
            # an anchored rule may hit the name without hitting this line.
            for name in _diff_names(line):
                hits += _hits(name, all_rules, commit=commit, path=name, line=None)
            continue
        elif in_diff and line.startswith("--- "):
            removed = (_side(line), removed[1])
            continue
        elif in_diff and line.startswith("+++ "):
            added = (_side(line), added[1])
            continue
        elif in_diff and hunk is not None:
            removed = (removed[0], int(hunk.group(1)))
            added = (added[0], int(hunk.group(3)))
            left = (int(hunk.group(2) or 1), int(hunk.group(4) or 1))
            # What follows "@@" is a line of the file: the one git names the hunk by.
            hits += content_hits(line[hunk.end() :], added[0], None, "new" if added[0] is not None else "old")
            continue
        elif binary is not None:
            # A binary file has no ``---`` or ``+++`` header: its name is on this line.
            old, new = binary.group(1), binary.group(2)
            for candidate in dict.fromkeys((old, new)):
                if candidate != "/dev/null":
                    name = candidate[2:]
                    hits += _hits(name, all_rules, commit=commit, path=name, line=None)
            not_scanned.append(
                {
                    "commit": commit,
                    "path": (new if new != "/dev/null" else old)[2:],
                    "reason": "binary diff",
                }
            )
            continue
        # Everything else around a hunk still carries file names, so it is scanned too.
        hits += _hits(line, all_rules, commit=commit, path=None, line=None)

    for hit in hits:
        if hit["path"] is not None:
            hit["path"] = _mask_path(str(hit["path"]), all_rules)
    for entry in not_scanned:
        if entry["path"] is not None:
            entry["path"] = _mask_path(str(entry["path"]), all_rules)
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
    all_rules = [*BUILTIN_RULES, *rules]
    tree = scan_tree(args.root, rules, args.exclude)
    history = scan_history(args.root, rules) if args.history else {"hits": [], "notScanned": []}
    result = {
        "root": _mask(str(args.root), all_rules),
        "hits": tree["hits"],
        "historyHits": history["hits"],
        "notScanned": [*tree["notScanned"], *history["notScanned"]],
    }
    result["clean"] = not result["hits"] and not result["historyHits"] and not result["notScanned"]
    emit_json(result, indent=2)
    return 0 if result["clean"] else 1
