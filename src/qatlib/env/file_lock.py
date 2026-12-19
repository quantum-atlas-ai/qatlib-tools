"""Cross-process exclusive locks for local state files."""
from contextlib import contextmanager
import os
from pathlib import Path
import time


@contextmanager
def locked_file(path: Path, *, blocking=True):
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        from qatlib.env.backends.windows_paths import locked_file as windows_lock

        with windows_lock(path, blocking=blocking):
            yield
        return
    import fcntl

    with path.open("a+b") as handle:
        flags = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
        fcntl.flock(handle.fileno(), flags)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@contextmanager
def locked_until(path: Path, deadline: float | None):
    """Acquire a lock with the same deadline as its caller's work."""
    from contextlib import ExitStack
    import subprocess

    with ExitStack() as stack:
        while True:
            try:
                stack.enter_context(locked_file(path, blocking=deadline is None))
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired("lock " + path.name, 0) from None
                time.sleep(min(remaining, 0.1))
        yield
