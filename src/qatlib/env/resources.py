"""Resource discovery and explicit, explainable build configuration.

This module never changes cgroups or silently lowers a user's configured values.
All sizes in the Python API are bytes and all timeouts are seconds (zero disables).
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field, replace
import math
import os
from pathlib import Path
import re
import shutil
import stat
import sys
from typing import Any, Mapping

GIB = 1024 ** 3
MIB = 1024 ** 2
DISK_SOFT_PERCENT = 85.0
DISK_HARD_PERCENT = 90.0


def volume_anchor(path: Path) -> tuple[Path, int | None]:
    """Find the volume of an existing path or a near future destination."""
    for _ in range(16):
        try:
            info = path.stat()
            if stat.S_ISDIR(info.st_mode):
                device = None if sys.platform == "win32" and not info.st_dev else info.st_dev
                return path, device
        except FileNotFoundError:
            pass
        if path == path.parent:
            break
        path = path.parent
    raise FileNotFoundError(path)


def volume_space(path: Path, *, soft_percent: float = DISK_SOFT_PERCENT,
                 hard_percent: float = DISK_HARD_PERCENT) -> dict:
    """Observe caller-available capacity and classify byte and inode watermarks."""
    if not 0 <= soft_percent <= hard_percent <= 100:
        raise ValueError("expected 0 <= soft disk percent <= hard disk percent <= 100")
    report = dict(probed_at=None, device=None, free_bytes=None, total_bytes=None,
                  available_percent=None, inodes_available=None, inodes_total=None,
                  state="unavailable", alerts=[])
    try:
        anchor, device = volume_anchor(path)
        if sys.platform == "win32" or not hasattr(os, "statvfs"):
            usage = shutil.disk_usage(anchor)
            free, total, inodes, inode_total = usage.free, usage.total, None, None
        else:
            fs = os.statvfs(anchor)
            block = fs.f_frsize or fs.f_bsize
            free, total = max(0, fs.f_bavail) * block, fs.f_blocks * block
            inode_total = fs.f_files if fs.f_files > 0 else None
            inodes = max(0, fs.f_favail) if inode_total is not None else None
    except (OSError, ValueError):
        report["alerts"].append("volume_unavailable")
        return report

    available = min(100.0, 100.0 * free / total) if total > 0 else None
    inode_available = min(100.0, 100.0 * inodes / inode_total) if inode_total else None
    alerts = report["alerts"]
    for metric, percent in (("disk", available), ("inodes", inode_available)):
        if percent is None:
            continue
        if percent <= 100 - hard_percent:
            alerts.append(f"{metric}_hard_limit")
        elif percent <= 100 - soft_percent:
            alerts.append(f"{metric}_soft_limit")
    state = ("blocked" if any(code.endswith("_hard_limit") for code in alerts) else
             "warning" if alerts else "ok" if available is not None else "unavailable")
    if available is None:
        alerts.append("volume_capacity_unknown")
    return {**report, "probed_at": str(anchor), "device": device, "free_bytes": free, "total_bytes": total,
            "available_percent": available, "inodes_available": inodes, "inodes_total": inode_total,
            "state": state}


def _counter(value: str | None) -> int | None:
    if value and len(value) <= 20 and value.isascii() and value.isdecimal():
        return int(value)
    return None


def cgroup_v2_sample(*, proc_root: Path = Path("/proc"), cgroup_root: Path = Path("/sys/fs/cgroup")) -> dict:
    """Read counters charged to this process's visible cgroup v2 membership."""
    def read(path):
        try:
            return _read(path) or ""
        except (OSError, ValueError):
            return ""

    result = dict(state="unavailable", memory_current_bytes=None, memory_peak_bytes=None,
                  memory_anon_bytes=None, memory_file_bytes=None, io=None)
    if sys.platform != "linux":
        return result
    membership = next((line[3:] for line in read(proc_root / "self/cgroup").splitlines()
                       if line.startswith("0::/")), None)
    if membership is None:
        return result
    try:
        directory = _ancestors(cgroup_root, membership)[0]
    except OSError:
        return result
    for name in ("current", "peak"):
        result[f"memory_{name}_bytes"] = _counter(read(directory / f"memory.{name}"))
    for line in read(directory / "memory.stat").splitlines():
        key, _, value = line.partition(" ")
        if key in ("anon", "file"):
            result[f"memory_{key}_bytes"] = _counter(value.strip())
    io = {}
    for line in read(directory / "io.stat").splitlines():
        if not (fields := line.split()):
            continue
        device, *fields = fields
        if not re.fullmatch(r"[0-9]+:[0-9]+", device):
            continue
        counters = {}
        for field in fields:
            key, _, raw = field.partition("=")
            if (value := _counter(raw)) is not None:
                counters[key] = value
        if counters:
            io[device] = counters
    result["io"] = io or None
    if any(value is not None for key, value in result.items() if key != "state"):
        result["state"] = "available"
    return result


def regular_files(root: Path):
    """Walk explicit measurement roots without following links or mount boundaries."""
    from qatlib.project.git import redirected_directory

    try:
        base = root.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(base.st_mode) or redirected_directory(root):
        raise ValueError(f"unsafe measurement directory: {root}")

    def fail(error):
        raise error

    for directory, dirs, files in os.walk(root, onerror=fail, followlinks=False):
        parent = Path(directory)
        dirs[:] = [name for name in dirs if not redirected_directory(parent / name)
                   and (parent / name).lstat().st_dev == base.st_dev]
        for name in files:
            path = parent / name
            info = path.lstat()
            if (stat.S_ISREG(info.st_mode) and info.st_dev == base.st_dev
                    and not getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
                yield path, info


class FileUsage:
    """Explicit scan accounting. Allocated bytes counts each inode once."""

    def __init__(self):
        self.logical_bytes = 0
        self.nlink = Counter()
        self.inodes = {}
        self.unidentified = 0

    def add(self, info: os.stat_result) -> None:
        self.logical_bytes += info.st_size
        self.nlink[str(info.st_nlink)] += 1
        size = (info.st_size, info.st_blocks * 512 if hasattr(info, "st_blocks") else None)
        if info.st_ino:
            self.inodes.setdefault((info.st_dev, info.st_ino), size)
        else:
            self.unidentified += 1

    def merge(self, other: FileUsage) -> None:
        self.logical_bytes += other.logical_bytes
        self.nlink.update(other.nlink)
        self.inodes.update(other.inodes)
        self.unidentified += other.unidentified

    def report(self) -> dict:
        sizes = self.inodes.values()
        return {"logical_bytes": self.logical_bytes, "file_entries": self.nlink.total(),
                "unique_inodes": len(self.inodes) if not self.unidentified else None,
                "unique_inode_bytes": sum(size for size, _ in sizes) if not self.unidentified else None,
                "allocated_bytes": sum(blocks for _, blocks in sizes) if not self.unidentified
                and all(blocks is not None for _, blocks in sizes) else None,
                "nlink": dict(sorted(self.nlink.items(), key=lambda row: int(row[0])))}


def memory_bytes(value: Any) -> int:
    """Parse a byte count or a binary size such as ``32GiB`` or ``32G``."""
    if isinstance(value, bool):
        raise ValueError("memory sizes cannot be booleans")
    if isinstance(value, int):
        result = value
    else:
        match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([KMGTPE]?)(?:i?B)?\s*", str(value), re.I)
        if not match:
            raise ValueError(f"invalid memory size: {value!r}")
        result = int(float(match[1]) * 1024 ** (" KMGTPE".index(match[2].upper())))
    if result <= 0:
        raise ValueError("memory size must be positive")
    return result


def _read(path: Path) -> str | None:
    try:
        return path.read_text().strip()
    except FileNotFoundError:
        return None


def _cpus(value: str) -> set[int]:
    result: set[int] = set()
    for part in value.split(","):
        if not part:
            continue
        ends = part.split("-")
        result.update(range(int(ends[0]), int(ends[-1]) + 1))
    return result


@dataclass(frozen=True)
class HostResources:
    physical_memory: int
    available_memory: int
    cpu_count: int
    effective_cpus: int
    memory_headroom: int
    limits: dict[str, Any] = field(default_factory=dict)

    @property
    def reserve(self) -> int:
        return max(2 * GIB, self.physical_memory // 10)

    @property
    def memory_budget(self) -> int:
        # Reserve OS headroom at the host level. A cgroup already expresses a
        # bounded allocation: subtracting a large host's reserve from that quota
        # can turn an otherwise usable runner into a one-byte automatic pool.
        return max(1, min(self.physical_memory - self.reserve,
                          self.available_memory - self.reserve, self.memory_headroom))

    @property
    def memory_capacity(self) -> int:
        limits = [entry[key] for entry in self.limits.get("cgroups", [])
                  for key in ("memory.max", "memory.high", "memory.limit_in_bytes", "memory.soft_limit_in_bytes")
                  if key in entry]
        return min(self.physical_memory, *limits) if limits else self.physical_memory

    @property
    def pool_memory_capacity(self) -> int:
        """Stable pool ceiling in bytes, independent of live memory headroom."""
        return max(1, min(self.physical_memory - self.reserve, self.memory_capacity))


def _ancestors(root: Path, relative: str) -> list[Path]:
    # Cgroup namespaces can expose a host-relative membership while mounting only
    # the namespace's root. In that case inspect the visible root, never escape it.
    child = root / relative.lstrip("/")
    if ".." in child.parts or not child.exists():
        child = root
    result = []
    while True:
        result.append(child)
        if child == root:
            return result
        child = child.parent


def _memory_headrooms(directory: Path, entry: dict[str, Any], *, v2: bool) -> list[int]:
    """Keep charged memory as the admission bound, including file cache.

    LRU counters do not promise reclaimable capacity. Missing or invalid usage
    must not turn a known finite limit into an entirely unused allocation.
    These reads are a snapshot, not a reservation; kernel caps still apply.
    """
    finite = []
    try:
        names = ("memory.max", "memory.high") if v2 else ("memory.limit_in_bytes", "memory.soft_limit_in_bytes")
        for name in names:
            raw = _read(directory / name)
            if raw is None or raw == "max":
                continue
            if not raw.isascii() or not raw.isdecimal():
                raise ValueError(f"invalid {name}")
            limit = int(raw)
            if not v2 and (limit == 0 or limit >= 2 ** 60):
                continue
            finite.append(limit)
            entry[name] = limit
        if not finite:
            return []
        usage = "memory.current" if v2 else "memory.usage_in_bytes"
        raw = _read(directory / usage)
        if raw is None or not raw.isascii() or not raw.isdecimal():
            raise ValueError(f"missing or invalid {usage}")
        current = int(raw)
        entry["memory.current"] = current
        return [max(0, value - current) for value in finite]
    except (OSError, ValueError) as error:
        entry["memory.error"] = str(error)
        return [0]


def probe_resources(*, proc_root: Path = Path("/proc"),
                    cgroup_root: Path = Path("/sys/fs/cgroup"),
                    cpu_count: int | None = None, affinity: set[int] | None = None) -> HostResources:
    """Read memory, affinity, cpusets and *all ancestor* cgroup v1/v2 limits.

    ``proc_root`` and ``cgroup_root`` allow tests to use real filesystem fixtures;
    explicit ``cpu_count``/``affinity`` isolate fixture values from the test host.
    """
    memory = {}
    for line in (_read(proc_root / "meminfo") or "").splitlines():
        key, _, value = line.partition(":")
        fields = value.split()
        if fields:
            memory[key] = int(fields[0]) * (1024 if len(fields) > 1 and fields[1] == "kB" else 1)
    if "MemTotal" not in memory:
        # Non-Linux platforms have no /proc. Avoid an aggressive CPU-only default.
        try:
            import psutil
            virtual = psutil.virtual_memory()
            memory = {"MemTotal": virtual.total, "MemAvailable": virtual.available}
        except Exception:
            memory = {"MemTotal": 4 * GIB, "MemAvailable": 4 * GIB}
    physical = memory["MemTotal"]
    available = memory.get("MemAvailable", memory.get("MemFree", physical))
    count = cpu_count if cpu_count is not None else (os.cpu_count() or 1)
    if affinity is None:
        affinity = set(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else set(range(count))
    allowed = set(affinity)
    quotas: list[float] = []
    headrooms = [physical]
    limits: dict[str, Any] = {"affinity": sorted(affinity), "cgroups": []}
    memberships = []
    for line in (_read(proc_root / "self/cgroup") or "").splitlines():
        number, controllers, relative = line.split(":", 2)
        memberships.append((controllers.split(",") if controllers else [], relative))
    for controllers, relative in memberships:
        v2 = not controllers
        roots = [(cgroup_root, {"cpu", "memory", "cpuset"})] if v2 else [
            (cgroup_root / controller, {controller}) for controller in controllers
        ]
        # The usual combined v1 mount is cpu,cpuacct rather than cpu.
        if not v2 and "cpu" in controllers and not (cgroup_root / "cpu").exists():
            roots = [(cgroup_root / "cpu,cpuacct" if root.name == "cpu" else root, kinds)
                     for root, kinds in roots]
        for root, kinds in roots:
            for directory in _ancestors(root, relative):
                entry: dict[str, Any] = {"path": str(directory)}
                if "cpu" in kinds:
                    if v2:
                        raw = _read(directory / "cpu.max")
                        if raw and raw.split()[0] != "max":
                            quota, period = map(int, raw.split())
                            if quota > 0 and period > 0:
                                quotas.append(quota / period)
                                entry["cpu_quota"] = quota / period
                    else:
                        quota = _read(directory / "cpu.cfs_quota_us")
                        period = _read(directory / "cpu.cfs_period_us")
                        if quota and period and int(quota) > 0 and int(period) > 0:
                            quotas.append(int(quota) / int(period))
                            entry["cpu_quota"] = int(quota) / int(period)
                if "cpuset" in kinds:
                    raw = (_read(directory / "cpuset.cpus.effective") or _read(directory / "cpuset.cpus"))
                    if raw:
                        cpuset = _cpus(raw)
                        allowed.intersection_update(cpuset)
                        entry["cpuset"] = sorted(cpuset)
                if "memory" in kinds:
                    headrooms.extend(_memory_headrooms(directory, entry, v2=v2))
                if len(entry) > 1:
                    limits["cgroups"].append(entry)
    quota_count = math.floor(min(quotas)) if quotas else count
    effective = max(1, min(count, len(allowed), quota_count))
    limits["effective_cpuset"] = sorted(allowed)
    limits["cpu_quota"] = min(quotas) if quotas else None
    return HostResources(physical, available, count, effective, min(headrooms), limits)


ENV_KEYS = {
    "jobs": ("QATLIB_JOBS",),
    "lean_threads": ("QATLIB_LEAN_THREADS", "LEAN_NUM_THREADS"),
    "memory_budget": ("QATLIB_MEMORY_BUDGET",),
    "heavy_jobs": ("QATLIB_HEAVY_JOBS",),
    "heavy_job_slots": ("QATLIB_HEAVY_JOB_SLOTS",),
    "lake_lookahead": ("QATLIB_LAKE_LOOKAHEAD",),
    "module_timeout": ("QATLIB_MODULE_TIMEOUT",),
    "stage_timeout": ("QATLIB_STAGE_TIMEOUT",),
    "heavy_patterns": ("QATLIB_HEAVY_PATTERNS",),
}


@dataclass
class ResolvedConfig:
    values: dict[str, Any]
    sources: dict[str, str]
    host: HostResources
    warnings: list[str]
    configuration: Any = None
    automatic: dict[str, Any] = field(default_factory=dict)

    def explain(self) -> dict[str, Any]:
        return {"values": self.values, "sources": self.sources, "warnings": self.warnings,
                "automatic": self.automatic,
                "configuration": self.configuration.explain() if self.configuration else {},
                "resources": {"physical_memory": self.host.physical_memory,
                              "available_memory": self.host.available_memory,
                              "memory_headroom": self.host.memory_headroom,
                              "reserve": self.host.reserve,
                              "logical_cpus": self.host.cpu_count,
                              "effective_cpus": self.host.effective_cpus,
                              "limits": self.host.limits}}

    def environment(self, base_env: Mapping[str, str] | None = None) -> dict[str, str]:
        result = dict(os.environ if base_env is None else base_env)
        result["LEAN_NUM_THREADS"] = str(self.values["lean_threads"])
        for name, variables in ENV_KEYS.items():
            value = self.values[name]
            result[variables[0]] = ",".join(value) if isinstance(value, list) else str(value)
        if self.configuration is not None:
            result["QATLIB_POOL_BUDGET_MIB"] = str(self.configuration.local_pool_mib)
            result["QATLIB_POOL_CPU"] = str(self.configuration.local_pool_cpu)
            result["QATLIB_MAX_COLD_MODULES"] = str(self.configuration.budget.max_cold_modules)
            result["QATLIB_MAX_REVERSE_MODULES"] = str(self.configuration.budget.max_reverse_modules)
        return result


def _config_file(path: Path, *, explicit: bool = False) -> dict[str, Any]:
    from qatlib.project.config import read_layer
    return {key: value for key, value in read_layer(path, explicit=explicit).items() if key in ENV_KEYS}


def _task_defaults(cpu: int, memory: int, explicit: Mapping[str, Any]) -> dict[str, Any]:
    # Leave capacity for other builds when the machine has room. Small pools
    # can devote their whole capacity to one task. Hard limits still apply.
    task_cpu = min(cpu, max(2, cpu // 2), 8)
    task_memory = min(memory, max(4 * GIB, memory // 2), 16 * GIB)
    budget = explicit.get("memory_budget", task_memory)
    threads = explicit.get("lean_threads", min(2, max(1, task_cpu // explicit.get("jobs", 1))))
    jobs = explicit.get("jobs", max(1, min(task_cpu // threads, budget // (4 * GIB))))
    return {"jobs": jobs, "lean_threads": threads, "memory_budget": budget,
            "heavy_jobs": 1, "heavy_job_slots": 1, "lake_lookahead": 0, "module_timeout": 1800.0, "stage_timeout": 10800.0,
            "heavy_patterns": []}


def resolve_config(repo: Path, cli: Mapping[str, Any] | None = None,
                   env: Mapping[str, str] | None = None, *,
                   probe: HostResources | None = None) -> ResolvedConfig:
    """Resolve CLI > environment > local > shared > compatibility > defaults."""
    from qatlib.project.config import load_config
    environment = os.environ if env is None else env
    host = probe if probe is not None else probe_resources()
    configuration = load_config(repo, environment, cli)
    capacity = host.pool_memory_capacity
    pool_mib = max(1, capacity // MIB)
    task_memory = min(capacity, max(2 * GIB, host.memory_budget))
    pool_cpu = host.effective_cpus
    automatic = {**_task_defaults(pool_cpu, task_memory, {}),
                 "local_pool_mib": pool_mib, "local_pool_cpu": pool_cpu}
    # Unconfigured pools adapt to host capacity; an explicit pool is never
    # enlarged by either a host probe or an individual task request.
    configuration = replace(configuration,
        local_pool_mib=pool_mib if configuration.sources["local_pool_mib"] == "automatic" else configuration.local_pool_mib,
        local_pool_cpu=pool_cpu if configuration.sources["local_pool_cpu"] == "automatic" else configuration.local_pool_cpu)
    values = _task_defaults(min(pool_cpu, configuration.local_pool_cpu),
                            min(task_memory, configuration.local_pool_mib * MIB),
                            configuration.resource_values)
    sources = dict.fromkeys(values, "automatic")
    values.update(configuration.resource_values)
    sources.update({key: configuration.sources[key] for key in configuration.resource_values})
    for key in ("jobs", "lean_threads", "heavy_jobs", "heavy_job_slots"):
        if key not in values:
            continue
        value = values[key]
        if isinstance(value, bool) or not str(value).isdigit() or int(value) < 1:
            raise ValueError(f"{key} must be a positive integer ({sources[key]})")
        values[key] = int(value)
    values["memory_budget"] = memory_bytes(values["memory_budget"])
    for key in ("module_timeout", "stage_timeout"):
        value = values[key]
        if isinstance(value, bool):
            raise ValueError(f"{key} must be a nonnegative number")
        values[key] = float(value)
        if not math.isfinite(values[key]) or values[key] < 0:
            raise ValueError(f"{key} must be a nonnegative finite number")
    patterns = values["heavy_patterns"]
    if isinstance(patterns, str):
        patterns = [part.strip() for part in patterns.split(",") if part.strip()]
    if not isinstance(patterns, list) or not all(isinstance(part, str) and part for part in patterns):
        raise ValueError("heavy_patterns must be an array of nonempty strings")
    values["heavy_patterns"] = patterns
    weight = values["heavy_job_slots"]
    lookahead = values["lake_lookahead"]
    if lookahead > values["jobs"]:
        raise ValueError("lake_lookahead cannot exceed jobs")
    if lookahead and weight <= 1:
        raise ValueError("lake_lookahead requires weighted compiler admission")
    if weight > values["jobs"]:
        raise ValueError("heavy_job_slots cannot exceed jobs")
    if weight > 1 and not patterns:
        raise ValueError("heavy_job_slots > 1 requires heavy_patterns")
    if weight > 1 and values["memory_budget"] < values["jobs"] * 2 * GIB:
        raise ValueError("weighted admission requires at least 2 GiB per slot")
    warnings = []
    if values["jobs"] * values["lean_threads"] > min(host.effective_cpus, configuration.local_pool_cpu):
        warnings.append("jobs × lean_threads exceeds effective or pool CPU capacity")
    if values["memory_budget"] > min(host.physical_memory, host.available_memory, host.memory_headroom,
                                      configuration.local_pool_mib * MIB):
        warnings.append("memory_budget exceeds available, cgroup or pool memory")
    elif min(host.memory_budget, configuration.local_pool_mib * MIB) < 2 * GIB:
        warnings.append("less than 2 GiB is available for the minimum build request")
    if values["jobs"] * 4 * GIB > values["memory_budget"]:
        warnings.append("jobs exceed the 4 GiB/job memory estimate")
    if values["heavy_jobs"] > values["jobs"]:
        warnings.append("heavy_jobs exceeds jobs; explicit values were retained")
    return ResolvedConfig(values, sources, host, warnings, configuration, automatic)
