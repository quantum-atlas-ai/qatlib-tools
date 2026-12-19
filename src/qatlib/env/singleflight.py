"""Host-local single flight backed by kernel locks.

Lock files are stable rendezvous points. The kernel releases ownership when a
process exits, even after a kill. A deadline only expires the waiter: replacing
the file or stealing a live producer's lock could admit two producers.
"""
from contextlib import ExitStack, contextmanager
import hashlib
import os
from pathlib import Path
import subprocess
import time

from qatlib.env.file_lock import locked_file, locked_until


def key_slot(key: str, *, slots: int) -> int:
    digest = hashlib.sha256(key.encode()).digest()
    return int.from_bytes(digest[:8], "big") % slots


def _key_path(root: Path, key: str) -> Path:
    from qatlib.project.git import redirected_directory

    directory = root / ".qatlib-locks"
    path = directory / f"{key_slot(key, slots=16384):04x}.lock"
    if any(redirected_directory(part) for part in (root, directory, path)):
        raise ValueError("single-flight lock storage must not be redirected")
    return path


def key_lock(root: Path, key: str, *, deadline: float | None = None):
    """Serialize a key, with bounded lock storage even for large caches."""
    return locked_until(_key_path(root, key), deadline)


@contextmanager
def key_locks(root: Path, keys, *, deadline: float | None = None):
    """Acquire a bounded batch in one order, including when keys share a slot."""
    with ExitStack() as stack:
        for path in sorted({_key_path(root, key) for key in keys}):
            stack.enter_context(locked_until(path, deadline))
        yield


def run_once(root: Path, key: str, *, reusable, produce, deadline: float | None = None):
    """Return existing output, or let the next owner produce it on a miss.

    `reusable` returns None on a miss. The producer must publish atomically
    and the predicate must check the published result, including its identity.
    """
    with key_lock(root, key, deadline=deadline):
        existing = reusable()
        return produce() if existing is None else existing


@contextmanager
def _shared_file(path: Path, *, blocking: bool):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        if os.name == "nt":
            import msvcrt
            import pywintypes
            import win32con
            import win32file

            handle = msvcrt.get_osfhandle(stream.fileno())
            position = pywintypes.OVERLAPPED()
            flags = 0 if blocking else win32con.LOCKFILE_FAIL_IMMEDIATELY
            try:
                win32file.LockFileEx(handle, flags, 1, 0, position)
            except pywintypes.error as error:
                if error.winerror == 33:  # ERROR_LOCK_VIOLATION
                    raise BlockingIOError(str(error)) from error
                raise
            try:
                yield
            finally:
                win32file.UnlockFileEx(handle, 1, 0, position)
        else:
            import fcntl

            flags = fcntl.LOCK_SH if blocking else fcntl.LOCK_SH | fcntl.LOCK_NB
            fcntl.flock(stream.fileno(), flags)
            try:
                yield
            finally:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


@contextmanager
def shared_lock(path: Path, *, deadline: float | None = None):
    """Share the legacy lock inode with peers, excluding old writers and GC."""
    from qatlib.project.git import redirected_directory

    if redirected_directory(path.parent) or redirected_directory(path):
        raise ValueError("shared lock storage must not be redirected")
    if deadline is None:
        with _shared_file(path, blocking=True):
            yield
        return
    with ExitStack() as stack:
        while True:
            try:
                stack.enter_context(_shared_file(path, blocking=False))
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired("lock " + path.name, 0) from None
                time.sleep(min(remaining, 0.1))
        yield


def try_key(root: Path, key: str):
    """Acquire without waiting, or raise BlockingIOError."""
    return locked_file(_key_path(root, key), blocking=False)
