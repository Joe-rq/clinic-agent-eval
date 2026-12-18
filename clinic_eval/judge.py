"""Optional LLM judge adapter: subprocess protocol, verdict checks and cache.

Scoring is deterministic by default. A rubric criterion may ask for an
``llm_judge`` condition; the scorer then calls a judge supplied by the caller.
The only built-in adapter runs an external command without a shell: one JSON
request on stdin, one JSON verdict on stdout. The verdict must rest on a quote
that appears verbatim in the target text, or it is rejected and the result is
``ungraded``. Nothing is cached unless a cache directory is given, and the
cache key binds the rubric hash, the snapshot hash and the judge version.

The cache never stores the quoted text: an entry holds the verdict and the
quote's span and SHA-256 in the target text, which the snapshot hash binds.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import secrets
import stat
import subprocess
import tempfile
import threading
from collections.abc import Iterable
from pathlib import Path
from typing import Any, Protocol

from .common import parse_json, same_file

DEFAULT_TIMEOUT = 60.0
MAX_TIMEOUT = 600.0
MAX_JUDGE_TEXT = 100_000
MAX_JUDGE_REQUEST = 1_048_576
MAX_JUDGE_OUTPUT = 65_536
MAX_CACHE_ENTRY = 65_536
MAX_QUOTE = 2000
_KEY_RE = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)
_READ_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
_DIR_FD_SUPPORTED = os.open in os.supports_dir_fd and os.replace in os.supports_dir_fd and os.stat in os.supports_dir_fd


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
    """Run an external command as the judge: JSON request on stdin, JSON verdict on stdout.

    stdout is read with a hard byte cap and the process is killed when it
    overflows or times out; stderr is discarded. The output is bounded in
    memory and on disk (no temporary files are used).
    """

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
        try:
            process = subprocess.Popen(
                self.argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        except (OSError, ValueError):
            raise JudgeError("cannot start judge command") from None
        return self._communicate(process, payload)

    def _communicate(self, process: subprocess.Popen[bytes], payload: bytes) -> Any:
        collected = bytearray()
        lock = threading.Lock()
        overflow = threading.Event()

        def drain() -> None:
            stream = process.stdout
            if stream is None:
                return
            try:
                while True:
                    chunk = stream.read(65536)
                    if not chunk:
                        break
                    with lock:
                        room = MAX_JUDGE_OUTPUT - len(collected)
                        if len(chunk) > room:
                            overflow.set()
                            break
                        collected.extend(chunk)
            except (OSError, ValueError):
                pass
            finally:
                try:
                    stream.close()
                except OSError:
                    pass
            if overflow.is_set():
                try:
                    process.kill()
                except OSError:
                    pass

        def feed() -> None:
            stream = process.stdin
            if stream is None:
                return
            try:
                stream.write(payload)
                stream.flush()
            except (OSError, ValueError):
                pass
            finally:
                try:
                    stream.close()
                except OSError:
                    pass

        writer = threading.Thread(target=feed, daemon=True)
        reader = threading.Thread(target=drain, daemon=True)
        writer.start()
        reader.start()
        timed_out = False
        try:
            process.wait(timeout=self.timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                process.kill()
            except OSError:
                pass
            try:
                process.wait(timeout=5)
            except (subprocess.TimeoutExpired, OSError):
                pass
        writer.join(timeout=1.0)
        reader.join(timeout=1.0 if timed_out else 2.0)
        if timed_out:
            raise JudgeError("judge timed out")
        if overflow.is_set():
            raise JudgeError("judge response is too large")
        if reader.is_alive():
            raise JudgeError("judge output did not close")
        for stream in (process.stdout, process.stdin):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        if process.returncode != 0:
            raise JudgeError(f"judge exited with status {process.returncode}")
        with lock:
            raw = bytes(collected)
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise JudgeError("judge response is not UTF-8") from None
        try:
            return parse_json(text, max_depth=8)
        except (ValueError, RecursionError):
            raise JudgeError("judge response is not valid JSON") from None


def cache_key(rubric_hash: str, snapshot_hash: str, judge_version: str, criterion_id: str, condition: str) -> str:
    """The cache key: a canonical JSON array of rubric hash, snapshot hash, judge version, criterion, condition."""
    payload = json.dumps(
        [rubric_hash, snapshot_hash, judge_version, criterion_id, condition],
        ensure_ascii=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(payload.encode("ascii")).hexdigest()


def _read_entry(directory: Path, name: str) -> bytes | None:
    """Read one regular file from the cache directory without blocking or following links."""
    if _DIR_FD_SUPPORTED:
        try:
            dir_fd = os.open(directory, _DIR_FLAGS)
        except OSError:
            return None
        try:
            try:
                fd = os.open(name, _READ_FLAGS, dir_fd=dir_fd)
            except OSError:
                return None
            return _read_fd(fd)
        finally:
            os.close(dir_fd)
    try:
        fd = os.open(directory / name, _READ_FLAGS)
    except OSError:
        return None
    return _read_fd(fd)


def _read_fd(fd: int) -> bytes | None:
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_CACHE_ENTRY:
            return None
        data = bytearray()
        while len(data) <= MAX_CACHE_ENTRY:
            chunk = os.read(fd, min(65_536, MAX_CACHE_ENTRY + 1 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
        if len(data) > MAX_CACHE_ENTRY:
            return None
        return bytes(data)
    except OSError:
        return None
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


class JudgeCache:
    """A directory of judge verdicts, one strict JSON file per cache key.

    Entries store only the verdict, the quote's span in the target text and
    the quote's SHA-256, never the quoted text itself. Files are created
    ``0600`` in a directory created ``0700``; reads and writes do not follow
    symbolic links, refuse non-regular files, and never overwrite a protected
    input or output path.
    """

    def __init__(self, directory: Path | str, protected: Iterable[Path | str] = ()) -> None:
        self.directory = Path(directory)
        self.protected = tuple(Path(item) for item in protected)

    def _name(self, key: str) -> str:
        if not isinstance(key, str) or _KEY_RE.fullmatch(key) is None:
            raise ValueError("cache key must be 64 lowercase hexadecimal characters")
        return f"{key}.json"

    def _check_protected(self, name: str) -> None:
        target = self.directory / name
        for item in self.protected:
            if same_file(target, item):
                raise ValueError("refusing to write a judge cache entry over an input or output file")

    def get(self, key: str, text: str) -> dict[str, Any] | None:
        """Return a cached, still-valid verdict, or None when there is none."""
        name = self._name(key)
        raw_bytes = _read_entry(self.directory, name)
        if raw_bytes is None or len(raw_bytes) > MAX_CACHE_ENTRY:
            return None
        try:
            raw = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            return None
        try:
            entry = parse_json(raw, max_depth=8)
        except (ValueError, RecursionError):
            return None
        if not isinstance(entry, dict) or set(entry) != {"key", "met", "quoteStart", "quoteEnd", "quoteHash"}:
            return None
        if entry.get("key") != key or not isinstance(entry.get("met"), bool):
            return None
        start, end, digest = entry.get("quoteStart"), entry.get("quoteEnd"), entry.get("quoteHash")
        if start is None and end is None and digest is None:
            quote = ""
        elif (
            isinstance(start, int)
            and not isinstance(start, bool)
            and isinstance(end, int)
            and not isinstance(end, bool)
            and 0 <= start < end <= len(text)
            and isinstance(digest, str)
            and _KEY_RE.fullmatch(digest) is not None
        ):
            quote = text[start:end]
            if hashlib.sha256(quote.encode("utf-8", "surrogatepass")).hexdigest() != digest:
                return None
        else:
            return None
        try:
            return verify_verdict({"met": entry["met"], "quote": quote}, text)
        except JudgeError:
            return None

    def put(self, key: str, verdict: dict[str, Any], text: str) -> None:
        name = self._name(key)
        checked = verify_verdict(verdict, text)
        quote = checked["quote"]
        if quote:
            start = text.find(quote)
            try:
                digest: str | None = hashlib.sha256(quote.encode("utf-8")).hexdigest()
            except UnicodeEncodeError:
                raise JudgeError("quote cannot be encoded as UTF-8") from None
            end: int | None = start + len(quote)
        else:
            start = end = digest = None
        entry = {
            "key": key,
            "met": checked["met"],
            "quoteStart": start,
            "quoteEnd": end,
            "quoteHash": digest,
        }
        data = (json.dumps(entry, indent=2, allow_nan=False) + "\n").encode("utf-8")
        self._write(name, data)

    def _write(self, name: str, data: bytes) -> None:
        self._check_protected(name)
        existed = self.directory.exists()
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not existed:
            try:
                os.chmod(self.directory, 0o700)
            except OSError:
                pass
        if _DIR_FD_SUPPORTED:
            self._write_atomic_dir_fd(name, data)
        else:
            self._write_atomic_path(name, data)

    def _write_atomic_dir_fd(self, name: str, data: bytes) -> None:
        try:
            dir_fd = os.open(self.directory, _DIR_FLAGS)
        except OSError as error:
            raise ValueError(f"cannot open judge cache directory: {error.strerror or 'error'}") from None
        temp_name = f".{name}.{os.getpid()}.{secrets.token_hex(8)}.tmp"
        temp_created = False
        try:
            try:
                existing = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            except FileNotFoundError:
                existing = None
            except OSError as error:
                raise ValueError(f"cannot inspect judge cache entry: {error.strerror or 'error'}") from None
            if existing is not None and not stat.S_ISREG(existing.st_mode):
                raise ValueError("refusing to write judge cache entry: the path is not a regular file")
            fd = os.open(
                temp_name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                0o600,
                dir_fd=dir_fd,
            )
            temp_created = True
            try:
                view = memoryview(data)
                while view:
                    written = os.write(fd, view)
                    if written <= 0:
                        raise OSError("short write")
                    view = view[written:]
            finally:
                os.close(fd)
            os.replace(temp_name, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            temp_created = False
        except OSError as error:
            raise ValueError(f"cannot write judge cache entry: {error.strerror or 'error'}") from None
        finally:
            if temp_created:
                try:
                    os.unlink(temp_name, dir_fd=dir_fd)
                except OSError:
                    pass
            os.close(dir_fd)

    def _write_atomic_path(self, name: str, data: bytes) -> None:
        target = self.directory / name
        try:
            info = os.lstat(target)
        except FileNotFoundError:
            info = None
        except OSError as error:
            raise ValueError(f"cannot inspect judge cache entry: {error.strerror or 'error'}") from None
        if info is not None and not stat.S_ISREG(info.st_mode):
            raise ValueError("refusing to write judge cache entry: the path is not a regular file")
        try:
            fd, temp = tempfile.mkstemp(dir=self.directory, prefix=f".{name}.", suffix=".tmp")
        except OSError as error:
            raise ValueError(f"cannot create judge cache file: {error.strerror or 'error'}") from None
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            os.chmod(temp, 0o600)
            os.replace(temp, target)
        except BaseException:
            try:
                os.unlink(temp)
            except OSError:
                pass
            raise
