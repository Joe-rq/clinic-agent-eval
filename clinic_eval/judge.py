"""Optional LLM judge adapter: subprocess protocol, verdict checks and cache.

Scoring is deterministic by default. A rubric criterion may ask for an
``llm_judge`` condition; the scorer then calls a judge supplied by the caller.
The only built-in adapter runs an external command without a shell: one JSON
request on stdin, one JSON verdict on stdout. The verdict must rest on a quote
that appears verbatim in the target text, or it is rejected and the result is
``ungraded``. Nothing is cached unless a cache directory is given, and the
cache key binds the rubric hash, the snapshot hash and the judge version.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Protocol

from .common import parse_json, write_text

DEFAULT_TIMEOUT = 60.0
MAX_TIMEOUT = 600.0
MAX_JUDGE_TEXT = 100_000
MAX_JUDGE_REQUEST = 1_048_576
MAX_JUDGE_OUTPUT = 65_536
MAX_CACHE_ENTRY = 65_536
MAX_QUOTE = 2000
_KEY_RE = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)


class JudgeError(Exception):
    """The judge gave no usable verdict; the affected criterion becomes undetermined."""


class Judge(Protocol):
    """What the scorer needs from a judge."""

    version: str

    def judge(self, request: dict[str, Any]) -> Any:
        """Answer one request with a verdict object (``met`` and ``quote``)."""
        ...


def verify_verdict(response: Any, text: str) -> dict[str, Any]:
    """Check a judge verdict and return ``{"met", "quote"}``; raise ``JudgeError`` otherwise.

    A verdict that says the condition is met must quote the target text
    verbatim. A verdict that says it is not met may quote nothing, or a
    verbatim excerpt as its basis.
    """
    if not isinstance(response, dict) or set(response) != {"met", "quote"}:
        raise JudgeError("verdict must be an object with exactly met and quote")
    met = response.get("met")
    if not isinstance(met, bool):
        raise JudgeError("met must be a boolean")
    quote = response.get("quote")
    if not isinstance(quote, str):
        raise JudgeError("quote must be a string")
    if len(quote) > MAX_QUOTE:
        raise JudgeError("quote is too long")
    if met and not quote:
        raise JudgeError("a met verdict needs a non-empty quote")
    if quote and quote not in text:
        raise JudgeError("quote does not appear verbatim in the target text")
    return {"met": met, "quote": quote}


class SubprocessJudge:
    """Run an external command as the judge: JSON request on stdin, JSON verdict on stdout."""

    def __init__(self, argv: list[str], version: str, timeout: float = DEFAULT_TIMEOUT) -> None:
        if not isinstance(argv, list) or not argv or not all(isinstance(item, str) and item for item in argv):
            raise ValueError("judge command must be a non-empty list of non-empty arguments")
        if not isinstance(version, str) or not version.strip() or len(version) > 100:
            raise ValueError("judge version must be a non-empty string of at most 100 characters")
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or not 0 < timeout <= MAX_TIMEOUT
        ):
            raise ValueError(f"judge timeout must be a positive number up to {MAX_TIMEOUT:g} seconds")
        self.argv = list(argv)
        self.version = version
        self.timeout = float(timeout)

    def judge(self, request: dict[str, Any]) -> Any:
        try:
            payload = json.dumps(request, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (UnicodeEncodeError, ValueError):
            raise JudgeError("judge request cannot be encoded as UTF-8 JSON") from None
        if len(payload) > MAX_JUDGE_REQUEST:
            raise JudgeError("judge request is too large")
        with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
            try:
                process = subprocess.Popen(self.argv, stdin=subprocess.PIPE, stdout=stdout, stderr=stderr)
            except (OSError, ValueError):
                raise JudgeError("cannot start judge command") from None
            try:
                process.communicate(input=payload, timeout=self.timeout)
            except subprocess.TimeoutExpired:
                self._stop(process)
                raise JudgeError("judge timed out") from None
            except (OSError, ValueError):
                self._stop(process)
                raise JudgeError("judge communication failed") from None
            if process.returncode != 0:
                raise JudgeError(f"judge exited with status {process.returncode}")
            stdout.seek(0)
            raw = stdout.read(MAX_JUDGE_OUTPUT + 1)
        if len(raw) > MAX_JUDGE_OUTPUT:
            raise JudgeError("judge response is too large")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise JudgeError("judge response is not UTF-8") from None
        try:
            return parse_json(text, max_depth=8)
        except (ValueError, RecursionError):
            raise JudgeError("judge response is not valid JSON") from None

    @staticmethod
    def _stop(process: subprocess.Popen[bytes]) -> None:
        process.kill()
        try:
            process.communicate(timeout=5)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass


def cache_key(rubric_hash: str, snapshot_hash: str, judge_version: str, criterion_id: str, condition: str) -> str:
    """The cache key: rubric hash, snapshot hash, judge version, criterion and condition."""
    joined = "\n".join((rubric_hash, snapshot_hash, judge_version, criterion_id, condition))
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


class JudgeCache:
    """A directory of judge verdicts, one strict JSON file per cache key."""

    def __init__(self, directory: Path | str) -> None:
        self.directory = Path(directory)

    def _path(self, key: str) -> Path:
        if _KEY_RE.fullmatch(key) is None:
            raise ValueError("cache key must be 64 lowercase hexadecimal characters")
        return self.directory / f"{key}.json"

    def get(self, key: str, text: str) -> dict[str, Any] | None:
        """Return a cached, still-valid verdict, or None when there is none."""
        path = self._path(key)
        if path.is_symlink():
            return None
        try:
            with path.open("rb") as handle:
                raw_bytes = handle.read(MAX_CACHE_ENTRY + 1)
        except OSError:
            return None
        if len(raw_bytes) > MAX_CACHE_ENTRY:
            return None
        try:
            raw = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            return None
        try:
            entry = parse_json(raw, max_depth=8)
        except (ValueError, RecursionError):
            return None
        if not isinstance(entry, dict) or set(entry) != {"key", "verdict"} or entry.get("key") != key:
            return None
        try:
            return verify_verdict(entry.get("verdict"), text)
        except JudgeError:
            return None

    def put(self, key: str, verdict: dict[str, Any]) -> None:
        path = self._path(key)
        if path.is_symlink():
            raise ValueError("refusing to write judge cache entry: the path is a symbolic link")
        self.directory.mkdir(parents=True, exist_ok=True)
        data = json.dumps({"key": key, "verdict": verdict}, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
        write_text(path, data)
