"""Render per-instance runner settings without touching running services."""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import re
import sys

from qatlib.project.envvars import legacy_name
from qatlib.env.resources import memory_bytes
from qatlib.env.runner_ops import resource_directives


def render(base: Path, systemd: Path, lane: str, instance: str, *, values=None,
           cpu_quota="infinity", memory_high="infinity", memory_max="infinity") -> dict:
    if lane not in {"pub", "dev", "secondary"} or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", instance):
        raise ValueError("invalid lane or instance")
    directives = resource_directives(cpu_quota=cpu_quota, memory_high=memory_high, memory_max=memory_max)
    values = dict(values or {})
    for key, value in values.items():
        if key == "memory_budget":
            values[key] = memory_bytes(value)
        elif key in {"jobs", "lean_threads", "heavy_jobs"}:
            if isinstance(value, bool) or not str(value).isdigit():
                raise ValueError(f"{key} must be a positive integer")
            values[key] = int(value)
            if values[key] < 1:
                raise ValueError(f"{key} must be positive")
        elif key in {"module_timeout", "stage_timeout"}:
            if isinstance(value, bool):
                raise ValueError(f"{key} must be a nonnegative number")
            values[key] = float(value)
            if not math.isfinite(values[key]) or values[key] < 0:
                raise ValueError(f"{key} must be nonnegative")
        else:
            raise ValueError(f"unknown runner setting: {key}")
    root = base / lane
    directory = root / "runners" / instance
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    config = directory / "resources.toml"
    config.write_text("[resources]\n" + "".join(f"{key} = {json.dumps(value)}\n" for key, value in sorted(values.items())))
    config.chmod(0o600)
    common = root / "runners/.env"
    environment = common.read_text() if common.is_file() else ""
    environment = "\n".join(line for line in environment.splitlines()
                            if not line.startswith(("LEAN_NUM_THREADS=", "QATLIB_RUNNER_CONFIG=",
                                                    legacy_name("QATLIB_RUNNER_CONFIG") + "=")))
    environment += f"\nQATLIB_RUNNER_CONFIG={config}\n"
    path = directory / ".env"
    path.write_text(environment)
    path.chmod(0o600)
    dropin = systemd / f"qatlas-{lane}-runner@{instance}.service.d/resources.conf"
    dropin.parent.mkdir(parents=True, exist_ok=True)
    dropin.write_text("[Service]\n" + directives)
    return {"environment": str(path), "config": str(config), "systemd": str(dropin)}


def main(argv=None):
    arguments = sys.argv[1:] if argv is None else argv
    if arguments[:1] == ["--unit-resource-directives"]:
        parser = argparse.ArgumentParser(description="Render CPU and memory directives for a systemd unit.")
        parser.add_argument("--cpu-quota", required=True)
        parser.add_argument("--memory-high", required=True)
        parser.add_argument("--memory-max", required=True)
        args = parser.parse_args(arguments[1:])
        print(resource_directives(**vars(args)), end="")
        return 0
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True, type=Path)
    parser.add_argument("--systemd-dir", required=True, type=Path)
    parser.add_argument("--lane", required=True)
    parser.add_argument("--instance", required=True)
    for key in ("jobs", "lean_threads", "memory_budget", "heavy_jobs", "module_timeout", "stage_timeout"):
        parser.add_argument("--" + key.replace("_", "-"))
    parser.add_argument("--cpu-quota", default="infinity")
    parser.add_argument("--memory-high", default="infinity")
    parser.add_argument("--memory-max", default="infinity")
    args = parser.parse_args(arguments)
    keys = ("jobs", "lean_threads", "memory_budget", "heavy_jobs", "module_timeout", "stage_timeout")
    print(json.dumps(render(args.base, args.systemd_dir, args.lane, args.instance,
                            values={key: getattr(args, key) for key in keys if getattr(args, key) is not None},
                            cpu_quota=args.cpu_quota, memory_high=args.memory_high, memory_max=args.memory_max)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
