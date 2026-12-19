from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, asdict
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid
from qatlib.env.file_lock import locked_file as _locked


def pool_state_dir() -> Path:
    from qatlib.locations import pool_paths
    return pool_paths()[2]


def _identity(pid: int) -> str | None:
    """Return a process creation identity suitable for PID-reuse checks."""
    if sys.platform.startswith("linux"):
        try:
            text = (Path("/proc") / str(pid) / "stat").read_text(encoding="ascii")
            return text.rsplit(") ", 1)[1].split()[19]
        except (OSError, IndexError):
            return None
    if sys.platform == "darwin":
        try:
            return subprocess.check_output(["ps", "-p", str(pid), "-o", "lstart="], text=True, stderr=subprocess.DEVNULL).strip() or None
        except (OSError, subprocess.SubprocessError):
            return None
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes
            kernel = ctypes.windll.kernel32
            kernel.OpenProcess.restype = wintypes.HANDLE
            kernel.GetProcessTimes.argtypes = [wintypes.HANDLE, *([ctypes.POINTER(wintypes.FILETIME)] * 4)]
            kernel.CloseHandle.argtypes = [wintypes.HANDLE]
            handle = kernel.OpenProcess(0x1000, False, int(pid))
            if not handle:
                return None
            created = wintypes.FILETIME(); exited = wintypes.FILETIME(); kernel_time = wintypes.FILETIME(); user_time = wintypes.FILETIME()
            try:
                if not kernel.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited), ctypes.byref(kernel_time), ctypes.byref(user_time)):
                    return None
                if exited.dwHighDateTime or exited.dwLowDateTime:
                    return None
                return f"{created.dwHighDateTime:08x}{created.dwLowDateTime:08x}"
            finally:
                kernel.CloseHandle(handle)
        except (OSError, AttributeError, TypeError):
            return None
    return None


@dataclass
class Lease:
    token: str
    pid: int
    start_identity: str
    memory_mib: int
    cpu: int
    heartbeat: float
    owner: str

    def alive(self, now: float | None = None, ttl: float = 90.0) -> bool:
        now = time.time() if now is None else now
        if now - self.heartbeat > ttl:
            return False
        if self.pid == os.getpid():
            return True
        # Inspect identity without signaling the owner. On Windows a zero
        # signal is a TerminateProcess exit code, not a POSIX liveness check.
        current = _identity(self.pid)
        return current is not None and current == self.start_identity


class PoolBusyError(RuntimeError):
    """The pool has enough total capacity, but current leases occupy it."""


@contextmanager
def _admission_lock(path):
    try:
        with _locked(path, blocking=False):
            yield
    except BlockingIOError as error:
        raise PoolBusyError("local build pool ledger is locked") from error


class Pool:
    schema_version = 1

    def __init__(self, *, budget_mib: int = 24576, budget_cpu: int = 4,
                 state_dir: Path | None = None, ttl: float = 90.0):
        if type(budget_mib) is not int or type(budget_cpu) is not int or min(budget_mib, budget_cpu) < 1:
            raise ValueError("pool limits must be positive integers")
        self.budget_mib, self.budget_cpu = budget_mib, budget_cpu
        self.state_dir = state_dir or pool_state_dir()
        self.ledger = self.state_dir / "ledger.json"
        self.lock_path = self.state_dir / "ledger.lock"
        self.ttl = ttl

    def _read(self) -> dict[str, object]:
        try:
            data = json.loads(self.ledger.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("schema_version", self.schema_version) != self.schema_version:
                raise ValueError("unsupported pool ledger schema")
            return data
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as error:
            raise ValueError("pool ledger is unreadable or corrupt; admission denied") from error

    def _reap(self, data: dict[str, object]) -> list[Lease]:
        rows = data.get("leases", [])
        try:
            if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                raise ValueError("invalid leases")
            leases = [Lease(**item) for item in rows]
            now = time.time()
            kept = [lease for lease in leases if lease.alive(now=now, ttl=self.ttl)]
            self._set_leases(data, kept)
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            raise ValueError("corrupt pool lease entries; admission denied") from error
        return kept

    @staticmethod
    def _set_leases(data, leases):
        data["leases"] = [asdict(lease) for lease in leases]
        if not leases:
            data.pop("lease_limits", None)
            data.pop("limits", None)
            return

        # Keep declarations keyed by token outside the lease rows so older
        # schema-v1 readers can still decode those rows. Snapshot the previous
        # aggregate for legacy tokens before replacing it with the live minimum.
        declarations = data.get("lease_limits", {})
        legacy = data.get("limits", {})
        active = {}
        for lease in leases:
            limits = declarations.get(lease.token, legacy)
            if any(type(limits[key]) is not int or limits[key] < 1 for key in ("memory_mib", "cpu")):
                raise ValueError("invalid lease limits")
            active[lease.token] = limits
        data["lease_limits"] = active
        data["limits"] = {key: min(limits[key] for limits in active.values()) for key in ("memory_mib", "cpu")}

    def _write(self, data):
        from qatlib.env.workspace import atomic_json

        atomic_json(self.ledger, data)

    def acquire(self, memory_mib: int, cpu: int = 1, *, owner: str = "local") -> Lease:
        if type(memory_mib) is not int or type(cpu) is not int or min(memory_mib, cpu) < 1:
            raise ValueError("pool requests must be positive integers")
        memory_mib, cpu = max(2048, int(memory_mib)), max(1, int(cpu))
        if memory_mib > self.budget_mib or cpu > self.budget_cpu:
            raise PoolCapacityError(f"request {memory_mib}MiB/{cpu}cpu exceeds pool hard limit {self.budget_mib}MiB/{self.budget_cpu}cpu")
        with _admission_lock(self.lock_path):
            data = self._read()
            original = data.copy()
            leases = self._reap(data)
            # Honor both the caller's ceiling and every active lease's ceiling.
            limits = data.get("limits", {})
            budget_mib = min(self.budget_mib, limits.get("memory_mib", self.budget_mib))
            budget_cpu = min(self.budget_cpu, limits.get("cpu", self.budget_cpu))
            used_mib = sum(x.memory_mib for x in leases)
            used_cpu = sum(x.cpu for x in leases)
            if used_mib + memory_mib > budget_mib or used_cpu + cpu > budget_cpu:
                if data != original:
                    self._write(data)
                if memory_mib > budget_mib or cpu > budget_cpu:
                    raise PoolBusyError("request exceeds the pool limits held by active leases")
                raise PoolBusyError(f"pool admission denied: used={used_mib}MiB/{used_cpu}cpu")
            pid = os.getpid()
            lease = Lease(uuid.uuid4().hex, pid, _identity(pid), memory_mib, cpu, time.time(), owner)
            data.setdefault("lease_limits", {})[lease.token] = {"memory_mib": self.budget_mib, "cpu": self.budget_cpu}
            self._set_leases(data, [*leases, lease])
            data["schema_version"] = self.schema_version
            self._write(data)
            return lease

    def heartbeat(self, lease: Lease) -> Lease:
        with _locked(self.lock_path):
            data = self._read()
            original = data.copy()
            leases = self._reap(data)
            for item in leases:
                if item.token == lease.token:
                    item.heartbeat = time.time()
                    break
            else:
                if data != original:
                    self._write(data)
                raise RuntimeError("lease is no longer active")
            self._set_leases(data, leases)
            self._write(data)
        lease.heartbeat = item.heartbeat
        return lease

    def release(self, lease: Lease) -> None:
        with _locked(self.lock_path):
            data = self._read()
            leases = [item for item in self._reap(data) if item.token != lease.token]
            self._set_leases(data, leases)
            self._write(data)

    def status(self, *, read_only=False) -> dict[str, object]:
        from contextlib import nullcontext
        with nullcontext() if read_only else _locked(self.lock_path):
            data = self._read()
            leases = self._reap(data)
            if not read_only:
                self._write(data)
            rows = [asdict(x) for x in leases]
            if read_only:
                for row in rows:
                    row.pop("token")
            limits = data.get("limits", {})
            return {"schema_version": self.schema_version, "budget_mib": min(self.budget_mib, limits.get("memory_mib", self.budget_mib)),
                    "budget_cpu": min(self.budget_cpu, limits.get("cpu", self.budget_cpu)), "used_mib": sum(x.memory_mib for x in leases),
                    "used_cpu": sum(x.cpu for x in leases), "leases": rows}

    def prune(self) -> dict[str, object]:
        return self.status()


def lease_id(lease: Lease) -> str:
    return hashlib.sha256(lease.token.encode()).hexdigest()[:12]


class PoolCapacityError(RuntimeError):
    """An impossible request must fail immediately, without waiting for leases."""
