"""What must not appear in a trace, defined once.

``validate`` rejects what these rules find and ``redact`` masks or removes it.
They share this module so that "validate rejects it" always means "redact can
clean it". ``leak-scan`` applies the contact and credential rules to source
trees, with a narrower path rule of its own.
"""

from __future__ import annotations

import re
from typing import Any

# The lookbehind keeps this linear: the local part is only tried where it
# starts, so a long run of characters without "@" is scanned once.
EMAIL = re.compile(r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
# Mainland mobile numbers, written together or in the usual 3-4-4 groups.
PHONE = re.compile(r"(?<!\d)(?:\+?86[- ]?)?1[3-9]\d[- ]?\d{4}[- ]?\d{4}(?!\d)")
# A cookie must look like one (``name=value``): a sentence such as
# "I ate a Cookie: two of them" is not a credential.
TOKEN = re.compile(
    r"(?:(?<![A-Za-z0-9_-])sk-[A-Za-z0-9_-]{16,}"
    r"|(?<![A-Za-z0-9_-])Bearer\s+[A-Za-z0-9._~+/=-]{8,}"
    r"""|(?<![A-Za-z0-9_-])["']?(?:set-)?cookie["']?\s*:\s*(?:"(?=[^"\n]*=[^"\n"]+)[^"\n]*"|[A-Za-z0-9_.\-]+=[^\n]*))""",
    re.IGNORECASE,
)
# A parsed header object carries the same secret under one of these key names.
SECRET_FIELD_KEYS = frozenset({"cookie", "set-cookie"})

_PEM_BEGIN = r"-----BEGIN (?:[A-Z ]*PRIVATE KEY(?: BLOCK)?)-----"
_PEM_END = r"-----END (?:[A-Z ]*PRIVATE KEY(?: BLOCK)?)-----"
# The whole block, so that redaction removes the key material and not just its header.
PRIVATE_KEY_BLOCK = re.compile(rf"{_PEM_BEGIN}.*?(?:{_PEM_END}|\Z)", re.DOTALL)
# Line-level form for scanners that work one line at a time: the header and the
# rest of its line, so a key serialized into one line (JSON escapes its
# newlines) is masked whole.
PRIVATE_KEY_LINE = re.compile(rf"{_PEM_BEGIN}.*")
# Where a multi-line key block ends, for scanners that go line by line.
PRIVATE_KEY_END = re.compile(_PEM_END)

_HOME_DIRS = "Users|home"
_MACHINE_DIRS = f"{_HOME_DIRS}|root|tmp|var|etc|opt|srv|mnt|media|private"
# A machine path has to start a path of its own: not after an ASCII word
# character, a slash, a dot or a dash, so that URLs and relative paths are
# left alone. A colon or a non-ASCII character before the slash is allowed
# (a PATH list, a label, Chinese text right before the path).
_NOT_A_PATH_START = r"(?<![A-Za-z0-9_/\\.\-])"
# A path component runs up to the next separator, quote or newline; it may
# hold spaces (a user directory whose name has one). A path with such a
# component is taken to its end of line or closing quote.
# A single quote ends a path when it closes a quoted one inside a sentence, but
# a name like O'Neil keeps it: inside a path only a quote before a letter stays.
_SEG = r"(?:[^/\\\n\"']|'(?=[A-Za-z]))"
_TAIL = r"(?:[^\n\"']|'(?=[A-Za-z]))"
_PATH_TAIL = rf"(?:{_SEG}+/{_TAIL}*|(?:[^\s\"']|'(?=[A-Za-z]))+)"
# A Windows path may arrive JSON-escaped, where each backslash is doubled.
# ``C:\`` alone is not a path: a component must start with a non-space.
_WINDOWS_PATH = rf"(?<![A-Za-z])[A-Za-z]:[\\/]+(?:{_SEG}+[\\/]+)*[^\s/\\\n\"]{_SEG}*"
# A UNC path needs a server and a share; a double backslash followed by text
# is not one. The share and what follows may hold spaces.
_UNC_PATH = rf"\\\\[^\\/\s\"'\n]+\\{_TAIL}*"
_HOME_ROOTED = rf"(?<!\\)\\(?:{_HOME_DIRS})\\{_TAIL}*"
_FILE_PREFIX = r"file://(?:localhost)?/"
# A home path runs to the end of its line or closing quote: the user name
# itself can hold spaces.
_HOME_POSIX = rf"{_NOT_A_PATH_START}/(?:{_HOME_DIRS})/{_TAIL}+"
_HOME_WINDOWS = rf"(?<![A-Za-z])[A-Za-z]:[\\/]+(?:{_HOME_DIRS})[\\/]+{_TAIL}+"
_FILE_HOME = rf"{_FILE_PREFIX}(?:{_HOME_DIRS})/{_TAIL}+"
_MACHINE_POSIX = rf"{_NOT_A_PATH_START}/(?:{_MACHINE_DIRS})/{_PATH_TAIL}"
_FILE_MACHINE = rf"{_FILE_PREFIX}(?:{_MACHINE_DIRS})/{_PATH_TAIL}"
# Trace rule: any drive path, UNC path or home directory. A trace must stay
# portable and anonymous. The home forms come first, so a user name with a
# space is matched to its end rather than up to the first space.
PERSONAL_PATH = re.compile(
    "|".join([_WINDOWS_PATH, _UNC_PATH, _HOME_ROOTED, _HOME_POSIX, _FILE_HOME, _FILE_MACHINE, _MACHINE_POSIX]),
    re.IGNORECASE,
)
# Source-tree rule is narrower: only home directories, so that documentation
# mentioning system directories such as ``/etc`` is left alone. The whole path
# is matched, user name included.
SOURCE_HOME_PATH = re.compile("|".join([_HOME_WINDOWS, _HOME_POSIX, _HOME_ROOTED, _FILE_HOME]), re.IGNORECASE)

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
PLACEHOLDERS = {kind: placeholder for kind, _, placeholder in REDACTIONS}
# When matches overlap, the replacement takes the name of the longest match;
# a tie goes to the more sensitive kind.
_KIND_PRIORITY = {"token": 3, "personal_path": 2, "email": 1, "phone": 0}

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


def masked_segments(text: str) -> list[tuple[int, int, str]]:
    """``(start, end, kind)`` for every sensitive match in ``text``, overlaps merged.

    Matches are found on the original text and only then merged, so one rule
    replacing text can never hide a match of another rule.
    """
    matches = sorted(
        (match.start(), match.end(), kind) for kind, pattern, _ in REDACTIONS for match in pattern.finditer(text)
    )
    merged: list[tuple[int, int, str]] = []
    for start, end, kind in matches:
        if merged and start < merged[-1][1]:
            last_start, last_end, last_kind = merged[-1]
            longest = (end - start, _KIND_PRIORITY[kind]) > (last_end - last_start, _KIND_PRIORITY[last_kind])
            merged[-1] = (last_start, max(last_end, end), kind if longest else last_kind)
        else:
            merged.append((start, end, kind))
    return merged


# How many masking passes are tried before giving up. One pass can create a
# new match next to its replacement (an email glued to a path, say).
MAX_MASK_PASSES = 8


def mask_text(text: str) -> str:
    """Replace every sensitive match with its fixed placeholder, until none is left."""
    for _ in range(MAX_MASK_PASSES):
        segments = masked_segments(text)
        if not segments:
            return text
        parts: list[str] = []
        position = 0
        for start, end, kind in segments:
            parts += [text[position:start], PLACEHOLDERS[kind]]
            position = end
        parts.append(text[position:])
        text = "".join(parts)
    raise ValueError("text could not be fully masked")


def safe_mask(text: str) -> str:
    """``mask_text`` that never raises: text that cannot be fully masked becomes a placeholder."""
    try:
        return mask_text(text)
    except ValueError:
        return "[MASKED]"


def masked_slice(text: str, start: int, end: int) -> str:
    """The masked form of ``text[start:end]``, judged with the context of the whole text.

    A slice that overlaps a sensitive span (for example the token part of
    ``Bearer <token>``) is replaced by that span's placeholder, so extracting a
    fragment can never show less masking than the full text would.
    """
    if not (isinstance(start, int) and isinstance(end, int) and 0 <= start <= end <= len(text)):
        raise ValueError("slice is out of range")
    if start == end:
        return ""
    segments = masked_segments(text)
    pieces: list[str] = []
    position = start
    for seg_start, seg_end, kind in segments:
        if seg_end <= start or seg_start >= end:
            continue
        overlap_start = max(start, seg_start)
        overlap_end = min(end, seg_end)
        if overlap_start > position:
            pieces.append(text[position:overlap_start])
        pieces.append(PLACEHOLDERS[kind])
        position = overlap_end
    if position < end:
        pieces.append(text[position:end])
    return safe_mask("".join(pieces))


# An unpaired surrogate can come out of json.loads for an escape such as "\ud800";
# it is not a character and cannot be written as UTF-8.
_SURROGATES = re.compile("[\ud800-\udfff]")


def has_lone_surrogate(text: str) -> bool:
    """True for text that cannot be encoded as UTF-8 (an unpaired surrogate)."""
    return _SURROGATES.search(text) is not None


def sanitize(text: str) -> str:
    """Replace unpaired surrogates with U+FFFD so the text can be written."""
    return _SURROGATES.sub("\ufffd", text)


def private_content(text: str) -> list[str]:
    """Kinds of private content in one string, by the same rules as privacy_problems."""
    kinds: list[str] = []
    for kind, pattern, _ in REDACTIONS:
        if pattern.search(text):
            kinds.append(kind)
    lowered = text.lower()
    if any(marker in lowered for marker in FULL_PAGE_MARKERS):
        kinds.append("full_page")
    if has_lone_surrogate(text):
        kinds.append("invalid_unicode")
    return kinds


def cookie_values(value: Any) -> list[str]:
    """Flatten a Cookie / Set-Cookie field of any JSON shape into ``name=value`` texts.

    Strings are kept as written; nested arrays are flattened; objects turn each
    leaf into ``key=value`` when the leaf does not already carry ``=``.
    """
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        found: list[str] = []
        for item in value:
            found.extend(cookie_values(item))
        return found
    if isinstance(value, dict):
        found = []
        for key, item in value.items():
            if isinstance(item, (dict, list)):
                found.extend(cookie_values(item))
            elif item is not None and not isinstance(item, bool):
                text = str(item)
                found.append(text if "=" in text else f"{key}={text}")
        return found
    if value is None or isinstance(value, bool):
        return []
    return [str(value)]


_COOKIE_PLACEHOLDER = re.compile(r"\[(?:EMAIL|PHONE|TOKEN|PATH|MASKED)\](?:_\d+)?\Z")


def cookie_text_is_masked(text: str) -> bool:
    """True when every cookie pair in ``text`` has an empty or placeholder value."""
    stripped = text.strip()
    if not stripped:
        return True
    for part in stripped.split(";"):
        segment = part.strip()
        if not segment:
            continue
        value = segment.split("=", 1)[1].strip() if "=" in segment else segment
        if value and _COOKIE_PLACEHOLDER.fullmatch(value) is None:
            return False
    return True


def _cookie_has_content(value: Any) -> bool:
    """True when a structured Cookie field still carries a non-placeholder value."""
    if isinstance(value, str):
        return not cookie_text_is_masked(value)
    if isinstance(value, list):
        return any(_cookie_has_content(item) for item in value)
    if isinstance(value, dict):
        return any(_cookie_has_content(item) for item in value.values())
    return value is not None


def secret_field_value(key: Any, item: Any) -> bool:
    """True when a Cookie / Set-Cookie field holds any credential content, in any JSON shape."""
    if str(key).lower() not in SECRET_FIELD_KEYS:
        return False
    return _cookie_has_content(item)


def header_secret_values(value: Any) -> list[str]:
    """Cookie texts inside header containers (pair arrays or name/value objects)."""
    found: list[str] = []
    if not isinstance(value, list):
        return found
    for item in value:
        if isinstance(item, (list, tuple)):
            if (
                len(item) >= 2
                and isinstance(item[0], str)
                and item[0].lower() in SECRET_FIELD_KEYS
                and _cookie_has_content(item[1])
            ):
                found.extend(cookie_values(item[1]))
            else:
                found.extend(header_secret_values(item))
        elif isinstance(item, dict):
            name = item.get("name") if isinstance(item.get("name"), str) else item.get("key")
            if isinstance(name, str) and name.lower() in SECRET_FIELD_KEYS and _cookie_has_content(item.get("value")):
                found.extend(cookie_values(item.get("value")))
            for child in item.values():
                found.extend(header_secret_values(child))
    return found


def header_pairs_contain_secret(value: Any) -> bool:
    """True for header containers holding a Cookie / Set-Cookie pair.

    Recognizes ``[["Cookie", "sid=..."]]`` (and tuples), ``{"name": "Cookie",
    "value": ...}`` / ``{"key": ..., "value": ...}`` objects, and nested lists.
    """
    return bool(header_secret_values(value))


def document_private_problem(document: Any, root: str = "document") -> str | None:
    """Describe the first private content in a JSON document, or return None.

    Keys, string values and numbers written as text are checked with
    :func:`private_content`; structured Cookie / Set-Cookie fields and identity
    keys are checked like trace privacy. The description never repeats the
    offending value.
    """
    stack: list[tuple[Any, str]] = [(document, root)]
    while stack:
        item, where = stack.pop()
        if isinstance(item, str):
            kinds = private_content(item)
            if kinds:
                return f"{where}: contains {kinds[0]}"
        elif isinstance(item, (int, float)) and not isinstance(item, bool):
            kinds = private_content(str(item))
            if kinds:
                return f"{where}: contains {kinds[0]}"
        elif isinstance(item, dict):
            for key, value in item.items():
                if isinstance(key, str):
                    kinds = private_content(key)
                    if kinds:
                        return f"{where}: a key contains {kinds[0]}"
                    if key in IDENTITY_KEYS:
                        return f"{where}: a key contains identity"
                if secret_field_value(key, value) or header_pairs_contain_secret(value):
                    return f"{where}: contains token"
                stack.append((value, f"{where}.{key}" if isinstance(key, str) else where))
        elif isinstance(item, list):
            if header_pairs_contain_secret(item):
                return f"{where}: contains token"
            for index, value in enumerate(item):
                stack.append((value, f"{where}[{index}]"))
    return None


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

    def walk(value: Any, path: str) -> None:
        if isinstance(value, dict):
            prefix = f"{path}." if path else ""
            if RAW_TEXT_KEY in value:
                note("raw_text", prefix + RAW_TEXT_KEY)
            for key, item in value.items():
                # A key can itself be sensitive: every path below names it masked,
                # shortened and made printable, never raw.
                name = sanitize(mask_text(str(key)))
                location = prefix + (name if len(name) <= 60 else name[:60] + "…")
                if key in IDENTITY_KEYS:
                    note("identity", location)
                if secret_field_value(key, item) or header_pairs_contain_secret(item):
                    note("token", location)
                scan(str(key), location)
                walk(item, location)
        elif isinstance(value, list):
            if header_pairs_contain_secret(value):
                note("token", path)
            for index, item in enumerate(value):
                walk(item, f"{path}[{index}]")
        elif isinstance(value, str):
            scan(value, path)
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            # A phone number can arrive as a JSON number.
            scan(str(value), path)

    walk(event, "")
    return list(found.items())
