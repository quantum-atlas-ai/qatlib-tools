"""Admission waiting and stable CLI failure categories."""
from contextlib import contextmanager
from contextvars import ContextVar
import argparse
import json
import math
from pathlib import Path
import sys
import time

from qatlib._errors import CacheError


class ResourceError(ValueError):
    """Resource requirements or enforcement blocked a managed command."""


class ResourceBusy(ResourceError):
    """A fresh resource snapshot may allow admission."""


class HostMemoryBusy(ResourceBusy):
    """The host has capacity, but currently lacks available memory."""


class ResourceControlError(ResourceError, OSError):
    """The platform could not set up the required resource controller."""


class AdmissionTimeout(ResourceBusy, TimeoutError):
    """The configured admission wait expired."""


class CacheTransportError(CacheError):
    """A transient transport failure blocked dependency or cache preparation."""

    result_fields = {"retryable": True}


def toolchain_failure(error):
    report(78, "toolchain_missing", str(error))
    return 78


def wait_seconds(value):
    try:
        seconds = float(value)
    except ValueError:
        seconds = -1
    if not math.isfinite(seconds) or seconds < 0:
        raise argparse.ArgumentTypeError("expected a nonnegative finite number of seconds")
    return seconds


def add_wait_option(parser, *, default=None):
    parser.add_argument("--wait-admission", type=wait_seconds, default=default, metavar="SECONDS",
                        help="total time to wait for host memory or a local pool lease")


_wait = ContextVar("admission_wait_seconds", default=None)


@contextmanager
def waiting(seconds):
    token = _wait.set(seconds)
    try:
        yield
    finally:
        _wait.reset(token)


def retry(attempt, *, default=0, deadline=None):
    configured = _wait.get()
    seconds = default if configured is None else configured
    if not math.isfinite(seconds) or seconds < 0:
        raise ResourceError("admission wait must be finite and nonnegative")
    if deadline is not None:
        seconds = min(seconds, max(0.0, deadline - time.monotonic()))
    started = None
    try:
        while True:
            try:
                return attempt()
            except ResourceBusy as error:
                if seconds == 0 or (configured is None and isinstance(error, HostMemoryBusy)):
                    raise
                now = time.monotonic()
                if started is None:
                    started = now
                    print(f"QATLIB_ADMISSION_WAIT {error}", file=sys.stderr, flush=True)
                remaining = started + seconds - now
                if remaining <= 0:
                    raise AdmissionTimeout(f"{error} (admission wait expired after {seconds:g}s)") from error
                time.sleep(min(1.0, remaining))
    finally:
        if configured is not None and started is not None:
            _wait.set(max(0, started + seconds - time.monotonic()))


def failure(error):
    if isinstance(error, ResourceError):
        status = 75 if isinstance(error, ResourceBusy) else 1
        category = "resource_admission"
        detail = getattr(error, "summary", str(error))
    else:
        status, category, detail = 69, "cache_admission", str(error)
        if phase := getattr(error, "qatlib_cache_phase", None):
            detail = f"{phase}: {detail}"
    report(status, category, detail, **getattr(error, "result_fields", {}))
    return status


def child_failure(error):
    if getattr(error, "qatlib_cache_phase", None):
        return failure(error)
    command = getattr(error, "qatlib_command", error.cmd)
    executable = Path(command[0]).stem.casefold() if isinstance(command, (list, tuple)) and command else ""
    if executable == "lake" and "--no-build" in command and error.returncode == 3:
        return failure(CacheError("Lake requires a rebuild for the requested --no-build command"))
    category = "lean_failed" if executable in {"lake", "lean"} else "command_failed"
    report(1, category, f"{executable or 'child'} exited {error.returncode}",
           child_exit_code=error.returncode)
    return 1


def report(status, category, detail, **fields):
    print("QATLIB_RESULT " + json.dumps({"category": category, "exit_code": status,
                                        "retryable": status == 75, "detail": detail, **fields},
                                        ensure_ascii=False),
          file=sys.stderr)
