"""Bounded resource observations shared by doctor and explicit inventory."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import stat
import time

from qatlib.env import resources
from qatlib.env.pool import Pool
from qatlib.locations import pool_paths, qatlib_home


MAX_SAMPLE_BYTES = 64 * 1024
SAMPLE_MAX_AGE_SECONDS = 24 * 60 * 60
SAMPLE_FIELDS = ("sampled_at", "eligible_worktrees", "covered_worktrees", "packages_logical_bytes",
                 "duplicate_package_bytes", "duplicate_package_ratio")


def package_sample_path(env) -> Path:
    return qatlib_home(env) / "state" / "package-measurement.json"


def write_package_sample(measurement: dict, env) -> None:
    from qatlib.env.workspace import atomic_json

    data = {"schema_version": 1, **{key: measurement[key] for key in SAMPLE_FIELDS}}
    if len((json.dumps(data, indent=2) + "\n").encode("utf-8")) > MAX_SAMPLE_BYTES:
        raise ValueError("package measurement exceeds snapshot limit")
    atomic_json(package_sample_path(env), data)


def read_package_sample(env, *, now: float | None = None) -> dict:
    result = {**dict.fromkeys(SAMPLE_FIELDS), "estimated": True, "stale": None, "reason": None}
    try:
        path = package_sample_path(env)
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_SAMPLE_BYTES:
            return {**result, "reason": "invalid_sample"}
        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(path, flags), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_SAMPLE_BYTES:
                return {**result, "reason": "invalid_sample"}
            data = json.loads(stream.read(MAX_SAMPLE_BYTES))
        if not isinstance(data, dict) or type(data.get("schema_version")) is not int or data["schema_version"] != 1:
            raise ValueError("unsupported package measurement")
        sampled_at, eligible, covered, logical, duplicate, ratio = (data[key] for key in SAMPLE_FIELDS)
        now = time.time() if now is None else now
        if (type(sampled_at) not in (int, float) or not math.isfinite(sampled_at) or not 0 <= sampled_at <= now
                or any(type(value) is not int or value < 0 for value in (eligible, covered, logical, duplicate))
                or covered > eligible or duplicate > logical or (not covered and logical)
                or (ratio is not None and type(ratio) not in (int, float))
                or ratio != (duplicate / logical if logical else None)):
            raise ValueError("invalid package measurement values")
    except FileNotFoundError:
        return {**result, "reason": "sample_missing"}
    except OSError:
        return {**result, "reason": "sample_unreadable"}
    except (KeyError, ValueError, OverflowError, RuntimeError):
        return {**result, "reason": "invalid_sample"}
    result.update({key: data[key] for key in SAMPLE_FIELDS})
    result["stale"] = now - sampled_at > SAMPLE_MAX_AGE_SECONDS
    if result["stale"]:
        result.update(duplicate_package_ratio=None, reason="sample_expired")
    elif not logical:
        result["reason"] = "no_package_data"
    return result


def _lake_flag(env, name: str) -> dict:
    raw = env.get(name, "").lower()
    if raw in {"y", "yes", "t", "true", "on", "1"}:
        return {"enabled": True, "source": "environment"}
    if raw in {"n", "no", "f", "false", "off", "0"}:
        return {"enabled": False, "source": "environment"}
    return {"enabled": None, "source": "configuration_or_default" if not raw else "unrecognized_environment"}


def _watermarks(env, soft: float | None, hard: float | None) -> tuple[float, float, str | None]:
    default_soft, default_hard = resources.DISK_SOFT_PERCENT, resources.DISK_HARD_PERCENT
    try:
        soft = float(env.get("QATLIB_DISK_SOFT_PERCENT", default_soft)) if soft is None else soft
        hard = float(env.get("QATLIB_DISK_HARD_PERCENT", default_hard)) if hard is None else hard
        if 0 <= soft <= hard <= 100:
            return soft, hard, None
    except (ValueError, TypeError):
        pass
    return default_soft, default_hard, "invalid_watermarks"


def collect_resource_summary(project: Path, env, *, cache: Path | None = None,
                             soft_percent: float | None = None, hard_percent: float | None = None,
                             resolved: resources.ResolvedConfig | None = None,
                             pool_status: dict | None = None) -> dict:
    """Collect volume, pool, host and receipt observations without walking a tree."""
    from qatlib.env.locked_package_pool import summary as package_pool_summary

    soft_percent, hard_percent, watermark_reason = _watermarks(env, soft_percent, hard_percent)
    if cache is None and env.get("LAKE_CACHE_DIR"):
        try:
            cache = project / Path(env["LAKE_CACHE_DIR"]).expanduser()
        except RuntimeError:
            pass
    volumes = {"worktree": resources.volume_space(project, soft_percent=soft_percent, hard_percent=hard_percent)}
    same_device = None
    if cache is not None:
        cache_volume = volumes["lake_cache"] = resources.volume_space(cache, soft_percent=soft_percent,
                                                                       hard_percent=hard_percent)
        project_device, cache_device = volumes["worktree"]["device"], cache_volume["device"]
        if project_device is not None and cache_device is not None:
            same_device = project_device == cache_device
    else:
        volumes["lake_cache"] = None
    alerts = [{"volume": volume, "code": code} for volume, values in volumes.items() if values is not None
              for code in values["alerts"]]

    try:
        host = resolved.host if resolved else resources.probe_resources()
        limits = [row[key] for row in host.limits.get("cgroups", []) for key in
                  ("memory.max", "memory.limit_in_bytes") if key in row]
        memory_limit = min(limits, default=None)
    except (OSError, ValueError, TypeError):
        host, memory_limit = None, None
    pool = dict.fromkeys(("active_leases", "heavy_slots", "memory_budget_bytes", "cpu_budget"))
    if resolved is not None:
        pool["heavy_slots"] = resolved.values["heavy_jobs"]
    try:
        if pool_status is None and host is not None:
            config = resolved.configuration if resolved else None
            budget_mib = config.local_pool_mib if config else max(1, host.pool_memory_capacity // resources.MIB)
            budget_cpu = config.local_pool_cpu if config else host.effective_cpus
            pool_status = Pool(budget_mib=budget_mib, budget_cpu=budget_cpu,
                               state_dir=pool_paths(env)[2]).status(read_only=True)
        if pool_status is not None:
            pool.update(active_leases=len(pool_status["leases"]),
                        memory_budget_bytes=pool_status["budget_mib"] * resources.MIB,
                        cpu_budget=pool_status["budget_cpu"])
    except (OSError, ValueError, TypeError, AttributeError, RuntimeError):
        pass

    return {"volumes": volumes, "watermarks": {"soft_percent": soft_percent, "hard_percent": hard_percent,
                                               "reason": watermark_reason},
            "alerts": alerts,
            "host": {"memory_limit_bytes": memory_limit, "effective_cpus": host.effective_cpus if host else None},
            "compile_pool": pool, "package_measurement": read_package_sample(env),
            "lake_reuse": {"artifact_cache": _lake_flag(env, "LAKE_ARTIFACT_CACHE"),
                           "restore_artifacts": _lake_flag(env, "LAKE_RESTORE_ARTIFACTS"),
                           "cache_directory": str(cache) if cache is not None else None, "same_device": same_device},
            "package_pool": package_pool_summary(env, project)}
