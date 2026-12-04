"""File-system helpers for the updater (stdlib only): retries for Windows AV/indexer locks, atomic JSON writes with
fsync, tolerant JSON reads, and a cross-process lock that the Go launcher can share."""
from __future__ import annotations

import json
import os
import shutil
import stat
import sys
import threading
import time
from pathlib import Path

RETRIES = 5  # Contracts: retry 5 x 200 ms on Windows PermissionError
RETRY_DELAY = 0.2
MAX_JSON = 4 << 20  # state/prepare/READY/latest files are tiny; anything bigger is garbage


def retry(fn, *args, attempts: int = RETRIES, delay: float = RETRY_DELAY, errors=(PermissionError,)):
    """Call fn(*args); on `errors` wait and retry (Windows: an AV scanner or indexer briefly holds a file).
    On other platforms PermissionError is a real error, so it is raised at once."""
    for i in range(attempts):
        try:
            return fn(*args)
        except errors:
            if sys.platform != "win32" or i == attempts - 1:
                raise
            time.sleep(delay)


def fsync_dir(path: Path) -> None:
    """Persist a rename on POSIX (no-op where directories can't be opened, e.g. Windows)."""
    if os.name != "posix":
        return
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def write_bytes_atomic(path: Path, data: bytes, tmp: Path | None = None) -> None:
    """Write `tmp` (default `<path>.tmp`), fsync, then os.replace over `path` (retried on Windows)."""
    path = Path(path)
    tmp = Path(tmp) if tmp else path.with_name(path.name + ".tmp")
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        retry(os.replace, tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    fsync_dir(path.parent)


def write_json_atomic(path: Path, obj, tmp: Path | None = None) -> None:
    write_bytes_atomic(path, (json.dumps(obj, indent=2, sort_keys=False) + "\n").encode("utf-8"), tmp)


def read_json(path: Path):
    """Parsed JSON object (dict) from `path`, or None when it is missing, unreadable, too big, not UTF-8, not JSON or
    not an object. Never raises: corrupted files are expected (power loss, disk full, a half-copied backup)."""
    try:
        with open(path, "rb") as fh:
            data = fh.read(MAX_JSON + 1)
        if len(data) > MAX_JSON:
            return None
        obj = json.loads(data.decode("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError, RecursionError):
        return None
    return obj if isinstance(obj, dict) else None


def _onerror(func, path, exc_info):
    # read-only files (Windows) block deletion: clear the flag and try again once
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        func(path)
    except OSError:
        raise exc_info[1]


def rmtree(path: Path) -> bool:
    """Delete a folder (retried on Windows). True when it is gone afterwards. Never raises."""
    path = Path(path)
    for i in range(RETRIES):
        if not os.path.lexists(path):
            return True
        try:
            if path.is_symlink() or path.is_file():
                path.unlink()
            else:
                if sys.version_info >= (3, 12):
                    shutil.rmtree(path, onexc=lambda f, p, e: _onerror(f, p, (type(e), e, None)))
                else:  # pragma: no cover
                    shutil.rmtree(path, onerror=_onerror)
        except OSError:
            if i < RETRIES - 1:
                time.sleep(RETRY_DELAY)
    return not os.path.lexists(path)


def unlink(path: Path) -> bool:
    try:
        retry(os.unlink, path, errors=(PermissionError,))
    except FileNotFoundError:
        pass
    except OSError:
        return False
    return True


# ---------------------------------------------------------------- cross-process lock

class LockTimeout(RuntimeError):
    pass


class _Held:
    """Per-path, per-process lock state: a thread lock plus the OS lock (one file handle, taken once)."""

    def __init__(self):
        self.tlock = threading.RLock()
        self.depth = 0
        self.fh = None


_HELD: dict[str, _Held] = {}
_GUARD = threading.Lock()


class FileLock:
    """Exclusive lock on a lock file, shared with other processes (the Go launcher, a second GUI).

    POSIX: ``flock(LOCK_EX)`` on the whole file; Windows: ``LockFile`` on byte 0 (``msvcrt.locking``), which
    conflicts with any ``LockFileEx`` range that covers byte 0. The OS drops the lock when the process dies, so a
    crash never leaves a stale lock. The lock file itself is never deleted (deleting it would race with lockers).
    Re-entrant within a thread; other threads of this process wait like other processes do.
    """

    def __init__(self, path: Path, timeout: float = 30.0, blocking: bool = True):
        self.path = Path(path)
        self.timeout = timeout
        self.blocking = blocking
        key = os.path.normcase(str(self.path.absolute()))
        with _GUARD:
            self._held = _HELD.setdefault(key, _Held())
        self._mine = 0

    def acquire(self) -> bool:
        h = self._held
        deadline = time.monotonic() + (self.timeout if self.blocking else 0)
        ok = h.tlock.acquire(timeout=self.timeout) if self.blocking else h.tlock.acquire(blocking=False)
        if not ok:
            if self.blocking:
                raise LockTimeout(f"{self.path} is locked by another thread")
            return False
        if h.depth:  # this thread already holds the OS lock
            h.depth += 1
            self._mine += 1
            return True
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fh = open(self.path, "a+b")
        except OSError:
            h.tlock.release()
            raise
        while True:
            if _try_lock(fh):
                h.fh, h.depth = fh, 1
                self._mine += 1
                return True
            if not self.blocking or time.monotonic() >= deadline:
                fh.close()
                h.tlock.release()
                if self.blocking:
                    raise LockTimeout(f"{self.path} is locked by another process")
                return False
            time.sleep(0.05)

    def release(self) -> None:
        h = self._held
        if not self._mine:
            return
        self._mine -= 1
        h.depth -= 1
        if not h.depth:
            fh, h.fh = h.fh, None
            try:
                _unlock(fh)
            finally:
                fh.close()
        h.tlock.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()


if os.name == "nt":  # pragma: no cover - exercised on Windows CI
    import msvcrt

    def _try_lock(fh) -> bool:
        try:
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False

    def _unlock(fh) -> None:
        try:
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
else:
    import fcntl

    def _try_lock(fh) -> bool:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False

    def _unlock(fh) -> None:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
