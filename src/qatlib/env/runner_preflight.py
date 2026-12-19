"""Read runner capacity and optional anonymous network evidence from the job context."""
from __future__ import annotations

import argparse
from fractions import Fraction
import json
import os
from pathlib import Path
import re
import shutil
import sys

from qatlib.env.ci_phase import positive_seconds
from qatlib.env.preflight_network import hostname, probe


LIMITS = ("memory.max", "cpu.max", "memory.swap.max", "pids.max")


def _mount_path(value: str) -> Path:
    return Path(re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), value))


def _v2_mounts(text: str) -> list[tuple[Path, Path]]:
    mounts = []
    for line in text.splitlines():
        left, _, right = line.partition(" - ")
        fields = left.split()
        if right.split()[:1] == ["cgroup2"] and len(fields) >= 6:
            root, mount = map(_mount_path, fields[3:5])
            if root.is_absolute() and mount.is_absolute() and ".." not in (*root.parts, *mount.parts):
                mounts.append((root, mount))
    return sorted(mounts, key=lambda pair: len(pair[0].parts))


def _limit_value(name: str, raw: str) -> int | Fraction | None:
    fields = raw.split()
    if name == "cpu.max":
        quota, period = fields
        if not period.isascii() or not period.isdecimal() or int(period) == 0:
            raise ValueError
        if quota == "max":
            return None
        if not quota.isascii() or not quota.isdecimal() or int(quota) == 0:
            raise ValueError
        return Fraction(int(quota), int(period))
    value, = fields
    if value == "max":
        return None
    if not value.isascii() or not value.isdecimal():
        raise ValueError
    return int(value)


def _read_limit(name: str, directories: list[Path]) -> dict:
    values = []
    for directory in directories:
        try:
            raw = (directory / name).read_text(encoding="ascii")
        except FileNotFoundError:
            continue  # A controller may start below the hierarchy root.
        except OSError:
            return {"status": "unreadable"}
        except UnicodeError:
            return {"status": "invalid"}
        try:
            values.append(_limit_value(name, raw))
        except ValueError:
            return {"status": "invalid"}
    if not values:
        return {"status": "missing"}
    finite = [value for value in values if value is not None]
    if not finite:
        return {"status": "unlimited", "value": "max"}
    effective = min(finite)
    if name == "cpu.max":
        return {"status": "finite", "value": float(effective),
                "quota_ratio": [effective.numerator, effective.denominator]}
    return {"status": "finite", "value": effective}


def cgroup_limits(proc: Path) -> dict:
    result = {"hierarchy": "unavailable", "coverage": "unavailable",
              "limits": {name: {"status": "unavailable"} for name in LIMITS}}
    try:
        memberships = (proc / "self/cgroup").read_text().splitlines()
        mounts = _v2_mounts((proc / "self/mountinfo").read_text())
    except (OSError, UnicodeError):
        return result
    v2 = [line[3:] for line in memberships if line.startswith("0::")]
    v1 = any(re.match(r"^[1-9][0-9]*:[^:]+:", line) for line in memberships)
    result["hierarchy"] = (("hybrid" if v1 else "unified") if v2 else ("legacy" if v1 else "unavailable"))
    if len(v2) != 1:
        return result
    membership = Path(v2[0])
    if not membership.is_absolute() or ".." in membership.parts:
        return result
    for root, mount in mounts:
        if not membership.is_relative_to(root):
            continue
        try:
            mount = mount.resolve(strict=True)
            scope = (mount / membership.relative_to(root)).resolve(strict=True)
            if not scope.is_dir() or not scope.is_relative_to(mount):
                continue
        except (OSError, RuntimeError):
            continue
        directories = [scope, *(parent for parent in scope.parents if parent.is_relative_to(mount))]
        result["coverage"] = "visible_hierarchy" if root == Path("/") else "subtree_only"
        result["limits"] = {name: _read_limit(name, directories) for name in LIMITS}
        return result
    return result


def _capacity(used: int, available: int, threshold: float) -> dict:
    if used < 0 or available < 0 or used + available == 0:
        return {"status": "unavailable"}
    percent = 100 * used / (used + available)
    return {"status": "high_watermark" if percent >= threshold else "ok",
            "used": used, "available": available, "used_percent": round(percent, 2)}


def filesystem(path: Path, disk_max: float, inode_max: float) -> dict:
    if os.name == "nt":
        try:
            usage = shutil.disk_usage(path)
        except OSError:
            return {key: {"status": "unavailable"} for key in ("bytes", "inodes")}
        return {"bytes": _capacity(usage.used, usage.free, disk_max), "inodes": {"status": "unsupported"}}
    try:
        fs = os.statvfs(path)
    except (AttributeError, OSError):
        return {key: {"status": "unavailable"} for key in ("bytes", "inodes")}
    return {"bytes": _capacity((fs.f_blocks - fs.f_bfree) * fs.f_frsize, fs.f_bavail * fs.f_frsize, disk_max),
            "inodes": _capacity(fs.f_files - fs.f_ffree, fs.f_favail, inode_max)}


def _host_context(proc: Path) -> dict:
    def read(name):
        try:
            return (proc / name).read_text().strip()
        except (OSError, UnicodeError):
            return ""

    init = read("1/comm")
    release = read("sys/kernel/osrelease")
    meminfo = read("meminfo")
    swap = {}
    for key in ("SwapTotal", "SwapFree"):
        match = re.search(fr"^{key}:\s+(\d+) kB$", meminfo, re.MULTILINE)
        if match:
            swap[f"{key[4:].lower()}_bytes"] = int(match[1]) * 1024
    return {"wsl": "microsoft" in release.lower() if release else None,
            "pid1_systemd": init == "systemd" if init else None,
            "host_swap": swap}


def collect(*, lane: str, workspace: Path, cache_dir: Path | None, disk_max: float, inode_max: float,
            network: bool, hosts: dict, timeout: float, env: dict, proc: Path = Path("/proc")) -> dict:
    cgroup = cgroup_limits(proc)
    host = _host_context(proc)
    storage = {"workspace": filesystem(workspace, disk_max, inode_max)}
    if cache_dir is not None:
        storage["cache"] = filesystem(cache_dir, disk_max, inode_max)
    required = ("git", "curl", "lean", "lake") if lane == "build" else ("git", "curl")
    dependencies = {name: {"available": shutil.which(name, path=env.get("PATH", os.defpath)) is not None,
                           "required": name in required} for name in (*required, "systemd-run")}
    routes = probe(hosts, timeout, env) if network else {name: {"status": "skipped"} for name in hosts}
    blockers = []
    if lane == "build":
        if cgroup["coverage"] != "visible_hierarchy":
            blockers.append("cgroup_coverage")
        for name in ("memory.max", "cpu.max"):
            limit = cgroup["limits"][name]
            if limit["status"] != "finite" or limit["value"] == 0:
                blockers.append(name)
        for name in ("memory.swap.max", "pids.max"):
            limit = cgroup["limits"][name]
            if limit["status"] not in ("finite", "unlimited") or (name == "pids.max" and limit["value"] == 0):
                blockers.append(name)
    blockers.extend(f"{area}.{metric}" for area, entries in storage.items()
                    for metric, item in entries.items() if item["status"] not in {"ok", "unsupported"})
    blockers.extend(name for name, item in dependencies.items() if item["required"] and not item["available"])
    blockers.extend(name for name, item in routes.items() if network and hosts[name] and item["status"] != "reachable")
    return {"schema_version": 1, "lane": lane, "status": "blocked" if blockers else "checks_passed",
            "blockers": blockers, "host": host, "cgroup": cgroup, "storage": storage,
            "dependencies": dependencies, "network": routes}


def summary(result: dict) -> str:
    cgroup = result["cgroup"]
    lines = [f"Runner {result['lane']} preflight: {result['status']}",
             f"cgroup: {cgroup['hierarchy']} ({cgroup['coverage']})"]
    lines.extend(f"  {name}: {item.get('value', item['status'])}" for name, item in cgroup["limits"].items())
    for area, entries in result["storage"].items():
        lines.extend(f"  {area} {metric}: {item.get('used_percent', '?')}% ({item['status']})"
                     for metric, item in entries.items())
    swap = result["host"]["host_swap"]
    if {"free_bytes", "total_bytes"} <= swap.keys():
        lines.append(f"  host swap: {swap['free_bytes']} of {swap['total_bytes']} bytes free")
    lines.append("  tools: " + ", ".join(f"{name}={'found' if item['available'] else 'missing'}"
                                          for name, item in result["dependencies"].items()))
    for name, item in result["network"].items():
        details = (", ".join(f"{route}={item[route]['status']}" for route in ("doh", "direct", "proxy"))
                   if "doh" in item else item["status"])
        lines.append(f"  {name}: {details}")
    if result["blockers"]:
        lines.append("Blockers: " + ", ".join(result["blockers"]))
    return "\n".join(lines)


def _percentage(text: str) -> float:
    value = positive_seconds(text)
    if value > 100:
        raise argparse.ArgumentTypeError("percentage must be in (0, 100]")
    return value


def add_options(parser, *, json_help="emit a JSON report"):
    parser.add_argument("--lane", choices=("build", "lint"), default="build")
    parser.add_argument("--workspace", type=Path, default=Path.cwd())
    parser.add_argument("--cache-dir", type=Path)
    parser.add_argument("--disk-max-percent", type=_percentage, default=90)
    parser.add_argument("--inode-max-percent", type=_percentage, default=90)
    parser.add_argument("--network", action="store_true", help="probe anonymous HTTPS paths without using credentials")
    parser.add_argument("--github-host", type=hostname, default="github.com")
    parser.add_argument("--gitea-host", type=hostname)
    parser.add_argument("--r2-host", type=hostname)
    parser.add_argument("--timeout", type=positive_seconds, default=4, help="network timeout per request in seconds")
    parser.add_argument("--json", action="store_true", help=json_help)


def collect_options(args):
    return collect(lane=args.lane, workspace=args.workspace, cache_dir=args.cache_dir,
                   disk_max=args.disk_max_percent, inode_max=args.inode_max_percent, network=args.network,
                   hosts={"github": args.github_host, "gitea": args.gitea_host, "r2": args.r2_host},
                   timeout=args.timeout, env=dict(os.environ))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    add_options(parser, json_help="write JSON to stdout and a summary to stderr")
    args = parser.parse_args(argv)
    result = collect_options(args)
    print(summary(result), file=sys.stderr if args.json else sys.stdout)
    if args.json:
        print(json.dumps(result, indent=2))
    return int(bool(result["blockers"]))


if __name__ == "__main__":
    sys.exit(main())
