"""Run and time CI phases with independent deadlines."""
from __future__ import annotations

import argparse
from collections.abc import Callable, Sequence
from io import BytesIO
import json
import math
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import threading
import time
from typing import BinaryIO
from uuid import uuid4

from qatlib.env import supervisor

LOG_LIMIT = 128 * 1024


def positive_seconds(value: str) -> float:
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError("expected a finite, positive duration") from None
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError("expected a finite, positive duration")
    return seconds


class _Tail:
    def __init__(self, fd, observe_chunk=None):
        self.observe_chunk = observe_chunk
        self.eof = False
        self.failed = False
        self.fd = fd
        self.data = bytearray()
        self.total = 0
        self.stop = threading.Event()

    def drain(self):
        try:
            while not self.stop.is_set():
                if os.name == "posix" and not select.select([self.fd], [], [], 0.05)[0]:
                    continue
                chunk = os.read(self.fd, 65536)
                if not chunk:
                    self.eof = True
                    break
                self.total += len(chunk)
                if self.observe_chunk is not None:
                    try:
                        self.observe_chunk(chunk)
                    except Exception:
                        # Continue draining to avoid blocking a writer. Never return a
                        # successful phase if the streaming observation was lost.
                        self.failed = True
                        self.observe_chunk = None
                self.data.extend(chunk)
                if len(self.data) > LOG_LIMIT:
                    del self.data[:-LOG_LIMIT]
        except OSError:
            self.failed = True
        finally:
            os.close(self.fd)

    def stream(self):
        if self.total <= len(self.data):
            return BytesIO(self.data)
        # A truncated first line cannot be recognized as a structured marker.
        start = self.data.find(b"\n")
        return BytesIO(self.data[start + 1:] if start >= 0 else b"")


def _supervised(command, *, cwd, env, stdout, timeout):
    options = {"cwd": cwd, "env": env, "stdout": stdout, "stderr": subprocess.STDOUT,
               "stdin": subprocess.DEVNULL, "timeout": timeout, "grace": 0.15}
    if os.name == "nt":
        from qatlib.env.backends.windows import JobObject

        job = JobObject("qatlib-phase-" + uuid4().hex)

        def attach(process):
            if not job.attach_pid(process.pid):
                raise OSError("cannot assign CI phase to a Windows Job Object")

        try:
            return supervisor.run(command, **options, process_callback=attach, cleanup_callback=job.close)
        finally:
            job.close()
    return supervisor.run(command, **options)


def run_phase(name: str, command: Sequence[str], *, cwd: Path, timeout: float,
              observe: Callable[[BinaryIO], dict] | None = None,
              observe_chunk: Callable[[bytes], None] | None = None) -> dict:
    """Stream chunks to an optional bounded counter and retain only a diagnostic tail."""
    from qatlib.env.runner_maintenance import Deferred, job_scope
    from qatlib.env.runner_ops import RunnerError

    started = time.monotonic()
    code = None
    read_fd, write_fd = os.pipe()
    tail = _Tail(read_fd, observe_chunk)
    reader = threading.Thread(target=tail.drain, daemon=True)
    reader.start()
    try:
        with job_scope(dict(os.environ), create_temp=True) as env:
            executable = Path(command[0])
            if executable.is_absolute() and not executable.is_file():
                raise FileNotFoundError
            process = _supervised(command, cwd=cwd, env=env, stdout=write_fd, timeout=timeout)
            code = process.returncode
            outcome = "success" if code == 0 else "failed"
    except (OSError, RunnerError) as error:
        outcome = "deferred" if isinstance(error, Deferred) else "launch_error"
    except subprocess.TimeoutExpired:
        outcome = "timeout"
    except (KeyboardInterrupt, supervisor.ProcessCancelled):
        outcome = "interrupted"
    except RuntimeError:
        outcome = "cleanup_failed"
    finally:
        os.close(write_fd)
        reader.join(timeout=0.5)
        if reader.is_alive():
            tail.stop.set()
            reader.join(timeout=0.1)
            outcome = "cleanup_failed"
    if outcome == "success" and (tail.failed or not tail.eof):
        outcome = "capture_failed"
    result = {"phase": name, "seconds": time.monotonic() - started, "outcome": outcome, "returncode": code,
              "output_bytes": tail.total, "output_truncated": tail.total > LOG_LIMIT}
    if observe_chunk is not None:
        result["stream_complete"] = not reader.is_alive() and not tail.failed and tail.eof
    if observe is not None and not reader.is_alive():
        with tail.stream() as log:
            result.update(observe(log))
    return result


def _event(phase: str, state: str, **fields) -> None:
    print("QATLIB_PHASE " + json.dumps({"phase": phase, "state": state, **fields}),
          file=sys.stderr, flush=True)


def _interrupt(_signum, _frame):
    raise KeyboardInterrupt


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("checkout", "prepare", "cache_restore", "lake_build",
                                          "lean_check", "lint"))
    parser.add_argument("--timeout", required=True, type=positive_seconds)
    parser.add_argument("--cwd", type=Path, default=Path.cwd())
    # Options belong to the wrapper before the separator and to the child after it.
    arguments = sys.argv[1:] if argv is None else argv
    separator = arguments.index("--") if "--" in arguments else len(arguments)
    args = parser.parse_args(arguments[:separator])
    command = arguments[separator + 1:]
    if not command:
        parser.error("supply a command after --")
    if os.name != "posix":
        parser.error("CI phase execution requires POSIX process groups")
    started = time.monotonic()
    previous = signal.signal(signal.SIGTERM, _interrupt)
    try:
        _event(args.phase, "start", timeout_s=args.timeout)
        result = run_phase(args.phase, command, cwd=args.cwd, timeout=args.timeout)
    except KeyboardInterrupt:
        result = {"phase": args.phase, "outcome": "interrupted", "seconds": time.monotonic() - started,
                  "returncode": None, "output_bytes": 0, "output_truncated": False}
    finally:
        signal.signal(signal.SIGTERM, previous)
    _event(args.phase, "done" if result["outcome"] == "success" else "error",
           elapsed_s=result["seconds"], outcome=result["outcome"], returncode=result["returncode"])
    print(json.dumps({"schema_version": 1, **result}))
    return {"success": 0, "timeout": 124, "interrupted": 130, "deferred": 75}.get(result["outcome"], 1)


if __name__ == "__main__":
    raise SystemExit(main())
