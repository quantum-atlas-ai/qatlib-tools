"""Stable exit codes and the public JSON report."""
import json
import sqlite3
import subprocess

from qatlib._errors import IndexUnavailable, QueryInputError, SnapshotUnavailable
from qatlib.env import admission, supervisor, toolchain
from qatlib.env.runner_ops import RunnerError


class UsageError(ValueError):
    """An invalid combination of command-line arguments."""


def failure(error):
    if isinstance(error, RunnerError):
        return error.exit_code, str(error)
    if isinstance(error, (UsageError, QueryInputError)):
        return 2, "usage"
    if isinstance(error, IndexUnavailable):
        return 69, "index_unavailable"
    if isinstance(error, SnapshotUnavailable):
        return 69, "snapshot_unavailable"
    if isinstance(error, sqlite3.OperationalError) and getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT:
        return 124, "timeout"
    if isinstance(error, toolchain.ToolchainMissing):
        return 78, "toolchain_missing"
    if isinstance(error, admission.ResourceBusy):
        return 75, "resource_admission"
    if isinstance(error, admission.ResourceError):
        return 1, "resource_admission"
    if isinstance(error, admission.CacheError) or getattr(error, "qatlib_cache_phase", None):
        return 69, "cache_admission"
    if isinstance(error, subprocess.TimeoutExpired):
        return 124, "timeout"
    if isinstance(error, supervisor.ProcessCancelled):
        return error.returncode, "cancelled"
    if isinstance(error, subprocess.CalledProcessError):
        command = getattr(error, "qatlib_command", error.cmd)
        if isinstance(command, list) and "--no-build" in command and error.returncode == 3:
            return 69, "cache_admission"
        return 1, "command_failed"
    return 1, getattr(error, "category", "failed")


def emit(command, code, payload, *, as_json, text=None):
    if not as_json:
        if text is not None:
            text()
        else:
            for key, value in payload.items():
                rendered = json.dumps(value, ensure_ascii=False) if isinstance(value, (list, dict)) else value
                print(f"{key}: {rendered}")
        return code

    status = payload.get("status", "ok" if code == 0 else "error")
    retryable = payload.get("retryable", code == 75)
    details = dict(payload)
    if isinstance(stages := payload.get("stages"), dict):
        details["stages"] = [{"name": name, "status": state} for name, state in stages.items()]
    diagnostics = [
        {"severity": "warning", "message": value} for value in payload.get("warnings", [])
    ]
    diagnostics.extend(payload.get("findings", []))
    category = None
    if code:
        category = payload.get("category", "failed")
        diagnostics.append({"severity": "error", "category": category,
                            "message": payload.get("detail", payload.get("config_error", status))})
    report = {**payload, "schema": 1, "command": command, "status": status, "exit_code": code,
              "retryable": retryable, "data": details, "diagnostics": diagnostics}
    if category:
        report["category"] = category
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return code
