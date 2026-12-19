"""Opt-in local JSONL timings. Only fixed labels and generated metadata are recorded."""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from enum import StrEnum
import json
import os
from pathlib import Path
import subprocess
import time
import uuid

from qatlib.env.file_lock import locked_file
from qatlib.env.supervisor import ProcessCancelled
from qatlib.project.git import redirected_directory

ENV_VAR = "QATLIB_TELEMETRY_FILE"
_parent_span = ContextVar("telemetry_parent_span", default=None)


class Phase(StrEnum):
    PREPARE = "prepare"
    TOOLCHAIN = "toolchain"
    WORKTREE_LOCK = "worktree-lock"
    CACHE_VALIDATION = "cache-validation"
    DEPENDENCIES = "dependency-resolution"
    CACHE_RESTORE = "cache-restoration"
    MANIFEST = "r2-manifest"
    ARTIFACTS = "r2-artifacts"
    CHECKPOINT_RESTORE = "checkpoint-restore"
    COLD_MODULE_ACCOUNTING = "cold-module-accounting"
    PREPARE_RECEIPT = "prepare-receipt"
    NO_BUILD = "no-build"
    LTAR_RESTORE = "ltar-restore"
    FALLBACK_BUILD = "fallback-build"
    OUTPUT_MANIFEST = "output-manifest"
    LAKE_LINT = "lake-lint"
    LAKE_TEST = "lake-test"
    LOCK_WAIT = "lock-wait"
    BUILD = "build"
    BUILD_GATE = "build-gate"
    LINT_GATE = "lint-gate"
    CHECK = "check"
    RETRIEVE = "retrieve"
    PR_CHECKS = "pr-checks"


def _append(path: Path, record: dict) -> None:
    lock = path.with_name(path.name + ".lock")
    if any(redirected_directory(item) for item in (path, path.parent, lock)):
        return
    with locked_file(lock):
        fd = os.open(path, os.O_APPEND | os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "ab") as stream:
            stream.write((json.dumps(record, separators=(",", ":")) + "\n").encode("ascii"))


@contextmanager
def span(phase: Phase, *, env=None, attempt: int = 1):
    """Time a stage using a monotonic clock and a context-local parent span."""
    if not isinstance(phase, Phase) or type(attempt) is not int or not 1 <= attempt <= 10000:
        raise ValueError("telemetry requires an enumerated phase and a valid attempt number")
    output = (os.environ if env is None else env).get(ENV_VAR)
    if not output:
        yield
        return
    span_id = uuid.uuid4().hex
    parent = _parent_span.get()
    token = _parent_span.set(span_id)
    started_at = datetime.now(UTC).isoformat()
    start = time.monotonic_ns()
    status = "ok"
    try:
        yield
    except (KeyboardInterrupt, ProcessCancelled):
        status = "cancelled"
        raise
    except subprocess.TimeoutExpired:
        status = "timeout"
        raise
    except BaseException:
        status = "error"
        raise
    finally:
        _parent_span.reset(token)
        record = {"schema_version": 1, "span_id": span_id, "parent_span": parent, "phase": phase.value,
                  "attempt": attempt, "status": status, "started_at": started_at,
                  "ended_at": datetime.now(UTC).isoformat(),
                  "elapsed_ms": round((time.monotonic_ns() - start) / 1_000_000, 3)}
        try:
            _append(Path(output).expanduser(), record)
        except (OSError, ValueError, RuntimeError):
            # Observation is best effort. An unavailable sink must preserve
            # the stage result and any original exception.
            pass
