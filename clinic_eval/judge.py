"""Optional LLM judge adapter: subprocess protocol, verdict checks and cache.

Scoring is deterministic by default. A rubric criterion may ask for an
``llm_judge`` condition; the scorer then calls a judge supplied by the caller.
The only built-in adapter runs an external command without a shell: one JSON
request on stdin, one JSON verdict on stdout. A positive verdict must rest on
a quote that appears verbatim in the target text (a negative verdict may quote
nothing), or it is rejected and the result is ``ungraded``. Nothing is cached
unless a cache directory is given, and the cache key binds the rubric hash,
the snapshot hash, the judge version, the criterion and the condition.

The cache never stores the quoted text: an entry holds the verdict, the
quote's span and SHA-256 in the target text, and a checksum over the entry.
Cache directories must be real directories owned by the current user and not
writable by others; entries are created ``0600`` in a directory created
``0700``; reads and writes do not follow symbolic links or accept non-regular
files, and never overwrite a protected input or output path.
"""

from __future__ import annotations

import atexit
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
import time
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
_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
# os.replace is not listed in os.supports_dir_fd although its POSIX implementation
# accepts dir fds; os.rename is what the capability table tracks.
_DIR_FD_SUPPORTED = all(function in os.supports_dir_fd for function in (os.open, os.stat, os.unlink, os.rename))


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

    A positive verdict must quote the target text verbatim and non-empty. A
    negative verdict may quote nothing, or a verbatim excerpt as its basis.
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


_LEAK_LOCK = threading.Lock()
_LEAKED_THREADS: list[threading.Thread] = []
_MAX_LEAKED_THREADS = 8
_REAP_LOCK = threading.Lock()
_PENDING_REAPS: list[subprocess.Popen[bytes]] = []


def _prune_leaks() -> None:
    with _LEAK_LOCK:
        _LEAKED_THREADS[:] = [thread for thread in _LEAKED_THREADS if thread.is_alive()]


def _prune_pending_reaps() -> None:
    """Reap killed children that have exited, without ever blocking the caller."""
    with _REAP_LOCK:
        _PENDING_REAPS[:] = [process for process in _PENDING_REAPS if process.poll() is None]


atexit.register(_prune_pending_reaps)


class SubprocessJudge:
    """Run an external command as the judge: JSON request on stdin, JSON verdict on stdout.

    stdout is read incrementally with a hard byte cap; the process is killed
    when the output overflows or the timeout passes. stderr is discarded. No
    temporary files are used, so neither a noisy nor a stuck judge can grow
    memory or disk without bound.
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
        _prune_pending_reaps()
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
        try:
            if os.name == "posix":
                return self._communicate_posix(process, payload)
            return self._communicate_threads(process, payload)
        except BaseException:
            # Any setup, I/O or parsing failure must leave no judge process behind.
            self._kill(process)
            raise

    @staticmethod
    def _kill(process: subprocess.Popen[bytes]) -> None:
        if process.poll() is not None:
            return
        try:
            process.kill()
        except OSError:
            pass
        try:
            # Never extend a judge deadline while reaping: poll once, non-blocking.
            process.wait(timeout=0)
        except (subprocess.TimeoutExpired, OSError):
            with _REAP_LOCK:
                _PENDING_REAPS.append(process)

    @staticmethod
    def _finish(raw: bytes) -> Any:
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise JudgeError("judge response is not UTF-8") from None
        try:
            return parse_json(text, max_depth=8)
        except (ValueError, RecursionError):
            raise JudgeError("judge response is not valid JSON") from None

    def _communicate_posix(self, process: subprocess.Popen[bytes], payload: bytes) -> Any:
        """Drive stdin/stdout non-blocking through a selector with one absolute deadline."""
        stdout, stdin = process.stdout, process.stdin
        selector = None
        try:
            try:
                import selectors

                selector = selectors.DefaultSelector()
            except (ImportError, OSError):
                raise JudgeError("cannot initialize judge selector") from None
            if stdout is None or stdin is None:
                raise JudgeError("judge pipes are unavailable")
            fd_out, fd_in = stdout.fileno(), stdin.fileno()
            try:
                os.set_blocking(fd_in, False)
                os.set_blocking(fd_out, False)
            except OSError:
                raise JudgeError("cannot configure judge pipes") from None
            collected = bytearray()
            offset = 0
            writing = bool(payload)
            reading = True
            reader_failed = False
            writer_failed = False
            overflow = False
            timed_out = False
            deadline = time.monotonic() + self.timeout
            try:
                selector.register(fd_out, selectors.EVENT_READ, "read")
                if writing:
                    selector.register(fd_in, selectors.EVENT_WRITE, "write")
            except (OSError, ValueError):
                raise JudgeError("cannot register judge pipes") from None
            if not writing:
                try:
                    stdin.close()
                except OSError:
                    pass
            exit_deadline: float | None = None
            while reading or writing:
                now = time.monotonic()
                if now >= deadline:
                    timed_out = True
                    break
                if process.poll() is not None:
                    if exit_deadline is None:
                        exit_deadline = now + 0.2
                    elif now >= exit_deadline:
                        break
                wait = min(deadline - now, 0.05)
                try:
                    events = selector.select(timeout=wait)
                except OSError:
                    reader_failed = True
                    break
                for key, _mask in events:
                    if key.data == "read":
                        try:
                            chunk = os.read(fd_out, 65_536)
                        except BlockingIOError:
                            continue
                        except OSError:
                            reader_failed = True
                            reading = False
                            try:
                                selector.unregister(fd_out)
                            except (KeyError, ValueError):
                                pass
                            break
                        if not chunk:
                            reading = False
                            try:
                                selector.unregister(fd_out)
                            except (KeyError, ValueError):
                                pass
                            continue
                        if len(collected) + len(chunk) > MAX_JUDGE_OUTPUT:
                            overflow = True
                            break
                        collected.extend(chunk)
                    else:
                        try:
                            written = os.write(fd_in, payload[offset : offset + 65_536])
                        except BlockingIOError:
                            continue
                        except OSError:
                            writer_failed = True
                            writing = False
                            try:
                                selector.unregister(fd_in)
                            except (KeyError, ValueError):
                                pass
                            break
                        if written <= 0:
                            writer_failed = True
                            writing = False
                            try:
                                selector.unregister(fd_in)
                            except (KeyError, ValueError):
                                pass
                            break
                        offset += written
                        if offset >= len(payload):
                            writing = False
                            try:
                                selector.unregister(fd_in)
                            except (KeyError, ValueError):
                                pass
                            try:
                                stdin.close()
                            except OSError:
                                pass
                if overflow:
                    break
            if overflow or timed_out:
                self._kill(process)
            else:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    self._kill(process)
                elif process.poll() is None:
                    try:
                        process.wait(timeout=remaining)
                    except subprocess.TimeoutExpired:
                        timed_out = True
                        self._kill(process)
                if not timed_out and time.monotonic() >= deadline:
                    timed_out = True
                    self._kill(process)
            if timed_out:
                raise JudgeError("judge timed out")
            if overflow:
                raise JudgeError("judge response is too large")
            if reader_failed:
                raise JudgeError("judge output could not be read")
            if process.returncode != 0:
                raise JudgeError(f"judge exited with status {process.returncode}")
            if reading:
                raise JudgeError("judge output did not close")
            if writing or writer_failed:
                raise JudgeError("judge did not receive the full request")
            return self._finish(bytes(collected))
        except BaseException:
            self._kill(process)
            raise
        finally:
            if selector is not None:
                try:
                    selector.close()
                except OSError:
                    pass
            for stream in (stdout, stdin):
                try:
                    if stream is not None and not stream.closed:
                        stream.close()
                except OSError:
                    pass

    def _communicate_threads(self, process: subprocess.Popen[bytes], payload: bytes) -> Any:
        """Non-POSIX fallback: bounded number of possibly leaked daemon threads."""
        _prune_leaks()
        with _LEAK_LOCK:
            if len(_LEAKED_THREADS) >= _MAX_LEAKED_THREADS:
                self._kill(process)
                raise JudgeError("too many unfinished judge processes")
        collected = bytearray()
        lock = threading.Lock()
        overflow = threading.Event()
        reader_failed = threading.Event()
        writer_failed = threading.Event()
        writer_done = threading.Event()
        reader_done = threading.Event()

        def drain() -> None:
            stream = process.stdout
            try:
                while stream is not None:
                    with lock:
                        remaining = MAX_JUDGE_OUTPUT - len(collected)
                    chunk = stream.read1(min(65_536, remaining + 1))
                    if not chunk:
                        break
                    with lock:
                        if len(chunk) > MAX_JUDGE_OUTPUT - len(collected):
                            overflow.set()
                            break
                        collected.extend(chunk)
            except (OSError, ValueError):
                reader_failed.set()
            finally:
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
                if overflow.is_set():
                    try:
                        process.kill()
                    except OSError:
                        pass
                reader_done.set()

        def feed() -> None:
            stream = process.stdin
            if stream is None:
                writer_done.set()
                return
            try:
                stream.write(payload)
                stream.flush()
            except (OSError, ValueError):
                writer_failed.set()
            finally:
                try:
                    stream.close()
                except OSError:
                    pass
                writer_done.set()

        writer = threading.Thread(target=feed, daemon=True)
        reader = threading.Thread(target=drain, daemon=True)
        writer.start()
        reader.start()
        timed_out = False
        try:
            process.wait(timeout=self.timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            self._kill(process)
        writer.join(timeout=0.1 if timed_out else 0.5)
        reader.join(timeout=0.1 if timed_out else 0.5)
        with _LEAK_LOCK:
            for thread in (writer, reader):
                if thread.is_alive():
                    _LEAKED_THREADS.append(thread)
        if timed_out:
            raise JudgeError("judge timed out")
        if overflow.is_set():
            raise JudgeError("judge response is too large")
        if reader_failed.is_set():
            raise JudgeError("judge output could not be read")
        if process.returncode != 0:
            raise JudgeError(f"judge exited with status {process.returncode}")
        if not reader_done.is_set():
            raise JudgeError("judge output did not close")
        if not writer_done.is_set() or writer_failed.is_set():
            raise JudgeError("judge did not receive the full request")
        with lock:
            raw = bytes(collected)
        return self._finish(raw)


def cache_key(rubric_hash: str, snapshot_hash: str, judge_version: str, criterion_id: str, condition: str) -> str:
    """The cache key: a canonical JSON array of rubric hash, snapshot hash, judge version, criterion, condition."""
    payload = json.dumps(
        [rubric_hash, snapshot_hash, judge_version, criterion_id, condition],
        ensure_ascii=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(payload.encode("ascii")).hexdigest()


def _directory_is_safe(info: os.stat_result) -> bool:
    """A real directory owned by this user, not writable by group or others."""
    if not stat.S_ISDIR(info.st_mode):
        return False
    getuid = getattr(os, "geteuid", None)
    if getuid is not None:
        if info.st_uid != getuid():
            return False
        if stat.S_IMODE(info.st_mode) & 0o022:
            return False
    return True


def _read_entry(directory: Path, name: str) -> bytes | None:
    """Read one regular file from a safe cache directory without blocking or following links."""
    try:
        info = os.lstat(directory)
    except OSError:
        return None
    if not _directory_is_safe(info):
        return None
    if _DIR_FD_SUPPORTED:
        try:
            dir_fd = os.open(directory, _DIR_FLAGS)
        except OSError:
            return None
        try:
            opened = os.fstat(dir_fd)
            if not _directory_is_safe(opened) or (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                return None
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


def _entry_stat_is_safe(info: os.stat_result, *, check_size: bool = False) -> bool:
    """A regular file owned by this user, not group/other writable and not hard-linked."""
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        return False
    if check_size and info.st_size > MAX_CACHE_ENTRY:
        return False
    getuid = getattr(os, "geteuid", None)
    if getuid is not None:
        if info.st_uid != getuid() or stat.S_IMODE(info.st_mode) & 0o022:
            return False
    return True


def _read_fd(fd: int) -> bytes | None:
    try:
        info = os.fstat(fd)
        if not _entry_stat_is_safe(info, check_size=True):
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


def _entry_checksum(entry: dict[str, Any]) -> str:
    payload = {key: entry[key] for key in ("key", "met", "quoteStart", "quoteEnd", "quoteHash")}
    text = json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(text.encode("ascii")).hexdigest()


class JudgeCache:
    """A directory of judge verdicts, one strict JSON file per cache key.

    Entries store only the verdict, the quote's span in the target text, the
    quote's SHA-256 and a checksum over those fields, never the quoted text
    itself. Files are created ``0600`` in a directory created ``0700``; only a
    real directory owned by the current user and not writable by others is
    used; reads and writes do not follow symbolic links, refuse non-regular
    files, and never overwrite a protected input or output path.
    """

    def __init__(self, directory: Path | str, protected: Iterable[Path | str] = ()) -> None:
        self.directory = Path(os.path.normpath(os.path.abspath(directory)))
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
        expected_keys = {"key", "met", "quoteStart", "quoteEnd", "quoteHash", "checksum"}
        if not isinstance(entry, dict) or set(entry) != expected_keys:
            return None
        checksum = entry.get("checksum")
        if not isinstance(checksum, str) or _KEY_RE.fullmatch(checksum) is None:
            return None
        try:
            if _entry_checksum(entry) != checksum:
                return None
        except (KeyError, TypeError, ValueError):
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
        entry: dict[str, Any] = {
            "key": key,
            "met": checked["met"],
            "quoteStart": start,
            "quoteEnd": end,
            "quoteHash": digest,
        }
        entry["checksum"] = _entry_checksum(entry)
        data = (json.dumps(entry, indent=2, allow_nan=False) + "\n").encode("utf-8")
        self._write(name, data)

    def _ensure_directory(self) -> os.stat_result:
        directory = self.directory
        try:
            info = os.lstat(directory)
        except FileNotFoundError:
            info = None
        except OSError as error:
            raise ValueError(f"cannot inspect judge cache directory: {error.strerror or 'error'}") from None
        if info is None:
            try:
                os.makedirs(directory, mode=0o700, exist_ok=False)
            except FileExistsError:
                pass
            except OSError as error:
                raise ValueError(f"cannot create judge cache directory: {error.strerror or 'error'}") from None
            else:
                try:
                    fd = os.open(directory, _DIR_FLAGS)
                except OSError as error:
                    raise ValueError(
                        f"cannot set judge cache directory permissions: {error.strerror or 'error'}"
                    ) from None
                try:
                    info = os.fstat(fd)
                    if not _directory_is_safe(info):
                        raise ValueError(
                            "judge cache directory must be a real directory owned by this user "
                            "and not writable by others"
                        )
                    try:
                        os.fchmod(fd, 0o700)
                    except OSError as error:
                        raise ValueError(
                            f"cannot set judge cache directory permissions: {error.strerror or 'error'}"
                        ) from None
                    info = os.fstat(fd)
                finally:
                    os.close(fd)
                if not _directory_is_safe(info):
                    raise ValueError(
                        "judge cache directory must be a real directory owned by this user and not writable by others"
                    )
                try:
                    current = os.lstat(directory)
                except OSError:
                    raise ValueError("judge cache directory disappeared") from None
                if (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino):
                    raise ValueError("judge cache directory changed while opening")
            try:
                info = os.lstat(directory)
            except OSError:
                raise ValueError("judge cache directory disappeared") from None
        if not _directory_is_safe(info):
            raise ValueError(
                "judge cache directory must be a real directory owned by this user and not writable by others"
            )
        return info

    def _write(self, name: str, data: bytes) -> None:
        self._check_protected(name)
        info = self._ensure_directory()
        if _DIR_FD_SUPPORTED:
            try:
                dir_fd = os.open(self.directory, _DIR_FLAGS)
            except OSError:
                raise ValueError("judge cache directory could not be opened safely") from None
            try:
                opened = os.fstat(dir_fd)
                if not _directory_is_safe(opened) or (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                    raise ValueError("judge cache directory changed while opening")
                self._write_dir_fd(dir_fd, name, data)
            finally:
                os.close(dir_fd)
            return
        try:
            again = os.lstat(self.directory)
        except OSError:
            raise ValueError("judge cache directory changed while opening") from None
        if not _directory_is_safe(again) or (again.st_dev, again.st_ino) != (info.st_dev, info.st_ino):
            raise ValueError("judge cache directory changed while opening")
        self._write_path(name, data)

    def _write_dir_fd(self, dir_fd: int, name: str, data: bytes) -> None:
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
            if existing is not None and not _entry_stat_is_safe(existing):
                raise ValueError("refusing to write judge cache entry: an existing entry is not safe")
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

    def _write_path(self, name: str, data: bytes) -> None:
        target = self.directory / name
        try:
            info = os.lstat(target)
        except FileNotFoundError:
            info = None
        except OSError as error:
            raise ValueError(f"cannot inspect judge cache entry: {error.strerror or 'error'}") from None
        if info is not None and not stat.S_ISREG(info.st_mode):
            raise ValueError("refusing to write judge cache entry: the path is not a regular file")
        if info is not None and not _entry_stat_is_safe(info):
            raise ValueError("refusing to write judge cache entry: an existing entry is not safe")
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
