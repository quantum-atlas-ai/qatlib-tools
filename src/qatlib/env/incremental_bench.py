"""Measure Lean edit feedback in caller-prepared, disposable project directories."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys
from typing import BinaryIO

from qatlib.env import resources
from qatlib.env.ci_phase import positive_seconds, run_phase


CHANGES = ("unchanged", "leaf_edit", "proof_body", "exported_interface", "new_leaf", "toolchain_or_dependency")
CACHES = ("warm", "cold", "exact_lock_restore")
PHASES = ("prepare", "cache_restore", "lean_check", "lake_build")
INPUTS = ("lean-toolchain", "lake-manifest.json", "lakefile.toml", "lakefile.lean")
LAKE_BUILD = re.compile(rb"^\s*(?:\S+\s+)?\[\d+/\d+\]\s+Built\s+([^\s:]+)(?:\s+\([^)]*\))?\s*$")
RUNTIME_INPUTS = ("qatlib.toml", "qatlib-env.toml", ".qatlib-env.local.toml", "pyproject.toml",
                  "python/pyproject.toml")
REUSE_MODES = {b"native_cache", b"reflink", b"copy", b"none"}


class _BuildCounts:
    """Deduplicate complete Lake Built events without retaining names or whole logs."""

    MAX_LINE = 128 * 1024
    MAX_MODULES = 131072

    def __init__(self):
        self._ids = set()
        self._pending = b""
        self._events = 0
        self._bytes = 0
        self._complete = True

    def _line(self, line):
        if len(line) > self.MAX_LINE:
            self._complete = False
            return
        match = LAKE_BUILD.fullmatch(line)
        if match:
            self._events += 1
            self._ids.add(hashlib.sha256(match[1]).digest())
            if len(self._ids) > self.MAX_MODULES:
                self._complete = False

    def feed(self, chunk):
        self._bytes += len(chunk)
        if not self._complete:
            return
        lines = (self._pending + chunk).split(b"\n")
        self._pending = lines.pop()
        if len(self._pending) > self.MAX_LINE:
            self._complete = False
            return
        for line in lines:
            self._line(line)
            if not self._complete:
                return

    def result(self):
        if self._complete and self._pending:
            self._line(self._pending)
            self._pending = b""
        return {
            "reported_built_modules": len(self._ids) if self._complete else None,
            "built_stream": {"complete": self._complete, "bytes": self._bytes,
                             "events": self._events if self._complete else None},
        }


def _cache_result(log: BinaryIO) -> dict:
    outcomes = {line.strip() for line in log
                if line.strip() in (b"QATLIB_CACHE_RESULT hit", b"QATLIB_CACHE_RESULT miss")}
    return {"cache_result": outcomes.pop().split()[-1].decode() if len(outcomes) == 1 else "unknown"}


def _input_path(project: Path, name: str) -> Path:
    path = (project / name).resolve()
    if Path(name).is_absolute() or not path.is_relative_to(project):
        raise ValueError("fingerprint files must be inside the project")
    return path


def _fingerprint(project: Path, paths: list[str]) -> dict:
    digest = {}
    for name in dict.fromkeys([*INPUTS, *paths]):
        path = _input_path(project, name)
        if path.is_file():
            with path.open("rb") as stream:
                digest[name] = hashlib.file_digest(stream, "sha256").hexdigest()
        else:
            digest[name] = None
    return digest


def _resource_paths(case: dict, base: Path, project: Path) -> dict:
    spec = case.get("resource_paths", {})
    if not isinstance(spec, dict) or set(spec) - {"worktrees", "lake_cache"}:
        raise ValueError("resource_paths accepts worktrees and lake_cache")
    worktrees = spec.get("worktrees", [str(project)])
    cache = spec.get("lake_cache")
    if (not isinstance(worktrees, list) or not worktrees
            or not all(isinstance(path, str) and path for path in worktrees)
            or (cache is not None and (not isinstance(cache, str) or not cache))):
        raise ValueError("resource_paths needs worktree paths and an optional Lake cache path")
    paths = {f"worktree_{index}": (base / path).resolve() for index, path in enumerate(worktrees, 1)}
    if cache is not None:
        paths["lake_cache"] = (base / cache).resolve()
    scan_roots = list(_scan_roots(paths).values())
    if any(a.is_relative_to(b) or b.is_relative_to(a) for i, a in enumerate(scan_roots) for b in scan_roots[:i]):
        raise ValueError("resource scan roots cannot overlap")
    return paths


def _scan_roots(paths: dict) -> dict:
    return {name: path if name == "lake_cache" else path / ".lake" for name, path in paths.items()}


def _file_usage(paths: dict) -> dict:
    total, packages, observations = resources.FileUsage(), resources.FileUsage(), {}
    complete = True
    for name, root in _scan_roots(paths).items():
        usage, deps = resources.FileUsage(), resources.FileUsage()
        try:
            for path, info in resources.regular_files(root):
                usage.add(info)
                if name != "lake_cache" and path.is_relative_to(root / "packages"):
                    deps.add(info)
        except (OSError, ValueError, RuntimeError):
            observations[name] = {"state": "unavailable"}
            complete = False
            continue
        observations[name] = {"state": "measured", **usage.report()}
        total.merge(usage)
        packages.merge(deps)
    return {"complete": complete, "total": total.report(), "packages": packages.report(), "scopes": observations}


def _volume_samples(paths: dict) -> dict:
    return {name: resources.volume_space(path) for name, path in _scan_roots(paths).items()}


def _volume_delta(before: dict, after: dict) -> dict:
    result = {}
    for name, old in before.items():
        new = after[name]
        same_volume = (old["device"] is not None and old["device"] == new["device"])
        delta = {key: new[key] - old[key] if same_volume and None not in (old[key], new[key]) else None
                 for key in ("free_bytes", "inodes_available")}
        result[name] = {"before": old, "after": new, "delta": delta}
    return result


def _io_delta(before: dict, after: dict) -> dict | None:
    if before["io"] is None or after["io"] is None:
        return None
    return {device: {key: value - previous[key] for key, value in counters.items()
                     if key in previous and value >= previous[key]}
            for device, counters in after["io"].items() if (previous := before["io"].get(device)) is not None}


def _validate(spec: dict, base: Path) -> tuple[list[dict], float]:
    if not isinstance(spec, dict) or spec.get("schema_version") != 1:
        raise ValueError("expected a version 1 benchmark spec")
    if not isinstance(spec.get("measure_storage", True), bool):
        raise ValueError("measure_storage must be a boolean")
    if not isinstance(spec.get("measure_rss", False), bool):
        raise ValueError("measure_rss must be a boolean")
    if spec.get("measure_rss") and (not sys.platform.startswith("linux") or not Path("/usr/bin/time").is_file()):
        raise ValueError("measure_rss requires GNU time on Linux")
    timeout = positive_seconds(spec.get("timeout_seconds", 120))
    cases = spec.get("cases")
    if not isinstance(cases, list) or not cases:
        raise ValueError("expected a nonempty cases array")
    cases_out = []
    names = set()
    for case in cases:
        if not isinstance(case, dict):
            raise ValueError("each case must be an object")
        name, group, cwd = (case.get(key) for key in ("name", "group", "cwd"))
        if not all(isinstance(value, str) and value for value in (name, group, cwd)) or name in names:
            raise ValueError("each case needs a unique name, a group, and a project cwd")
        names.add(name)
        cache, change = case.get("cache"), case.get("change")
        if cache not in CACHES or change not in CHANGES:
            raise ValueError("unknown cache state or change class")
        project = (base / cwd).resolve(strict=True)
        if not project.is_dir():
            raise ValueError("case cwd must be a project directory")
        paths, commands = case.get("fingerprint_files", []), case.get("commands")
        if not isinstance(paths, list) or not all(isinstance(path, str) and path for path in paths):
            raise ValueError("fingerprint_files must be a list of relative paths")
        for path in (*INPUTS, *paths):
            _input_path(project, path)
        if not isinstance(commands, dict) or not {"lake_build", "lean_check"}.intersection(commands):
            raise ValueError("supply a lake_build or lean_check command")
        for phase, command in commands.items():
            if (phase not in PHASES or not isinstance(command, list) or not command
                    or not all(isinstance(arg, str) and "\0" not in arg for arg in command)
                    or not command[0]):
                raise ValueError("each command must be an argv array for a known phase")
        if cache == "exact_lock_restore" and "cache_restore" not in commands:
            raise ValueError("exact_lock_restore requires a cache_restore command")
        cases_out.append({**case, "measure_rss": spec.get("measure_rss", False),
                          "measure_storage": spec.get("measure_storage", True),
                          "project": project, "fingerprint_files": paths,
                          "resource_paths": _resource_paths(case, base, project)})
    return cases_out, timeout


def _sample(case: dict, timeout: float) -> dict:
    project = case["project"]
    records = {}
    blocked = False
    reuse = set()
    paths = case["resource_paths"]
    volume_before, cgroup_before = _volume_samples(paths), resources.cgroup_v2_sample()
    for phase in PHASES:
        if phase == "cache_restore":
            inputs = _fingerprint(project, case["fingerprint_files"])
            # Hash local runtime configuration separately. Proof sources supplied
            # as fingerprint_files can intentionally differ between versions.
            runtime = _fingerprint(project, RUNTIME_INPUTS)
        command = case["commands"].get(phase)
        if blocked or command is None:
            records[phase] = {"phase": phase, "outcome": "blocked" if blocked and command else "skipped",
                              "seconds": None, "returncode": None}
            continue
        counts = _BuildCounts() if phase == "lake_build" else None
        modes = set()
        if case["measure_rss"]:
            command = ["/usr/bin/time", "-f", r"\nQATLIB_PEAK_KIB %M", "--", *command]

        def observe_phase(log):
            result = _cache_result(log) if phase == "cache_restore" else {}
            log.seek(0)
            peaks = []
            for line in log:
                if case["measure_rss"] and (m := re.fullmatch(rb"QATLIB_PEAK_KIB ([0-9]{1,16})", line.strip())):
                    peaks.append(int(m[1]))
                prefix, _, mode = line.strip().partition(b" ")
                if prefix == b"QATLIB_REUSE_MODE" and mode in REUSE_MODES:
                    modes.add(mode.decode("ascii"))
            if case["measure_rss"]:
                result["peak_rss_kib"] = peaks[0] if len(peaks) == 1 else None
            return result

        record = records[phase] = run_phase(
            phase, command, cwd=project, timeout=timeout, observe=observe_phase,
            observe_chunk=counts.feed if counts is not None else None)
        if counts is not None:
            # Preserve observed progress on a failed compiler run. The regression
            # gate independently rejects every unsuccessful phase.
            if record.get("stream_complete") is True:
                record.update(counts.result())
            else:
                record.update(reported_built_modules=None, built_stream={"complete": False})
        if record["outcome"] == "success":
            reuse.update(modes)
        if phase == "cache_restore" and record["outcome"] != "success":
            record["cache_result"] = "unknown"
        if phase in ("prepare", "cache_restore") and record["outcome"] != "success":
            blocked = True
    volume_after, cgroup_after = _volume_samples(paths), resources.cgroup_v2_sample()
    metrics = {"files": _file_usage(paths) if case["measure_storage"] else None,
               "volumes": _volume_delta(volume_before, volume_after),
               "cgroup_v2": {"before": cgroup_before, "after": cgroup_after,
                             "io_delta": _io_delta(cgroup_before, cgroup_after)},
               "reuse_mode": next(iter(reuse)) if len(reuse) == 1 else "none", "reuse_observed": len(reuse) == 1}
    # Compare execution settings without serializing arbitrary command lines.
    settings = {name: os.getenv(name) for name in (
        "QATLIB_JOBS", "QATLIB_LEAN_THREADS", "QATLIB_MEMORY_BUDGET", "QATLIB_HEAVY_JOBS",
        "QATLIB_HEAVY_JOB_SLOTS", "QATLIB_HEAVY_PATTERNS", "QATLIB_PROFILE", "QATLIB_POOL_BUDGET_MIB", "QATLIB_POOL_CPU",
        "QATLIB_STAGE_TIMEOUT", "QATLIB_MODULE_TIMEOUT", "QATLIB_MAX_COLD_MODULES",
        "QATLIB_MAX_REVERSE_MODULES", "LEAN_NUM_THREADS", "LAKE_ARTIFACT_CACHE", "LAKE_NO_CACHE")}
    signature = hashlib.sha256(json.dumps(
        [case["commands"], settings, runtime, sorted(inputs), timeout, case["measure_rss"], case["measure_storage"]],
        sort_keys=True).encode()).hexdigest()
    return {**{key: case[key] for key in ("name", "group", "change", "cache")},
            "execution_sha256": signature,
            "inputs_sha256": inputs, "phases": records, "resources": metrics}


def _quantiles(values: list[float]) -> dict:
    ordered = sorted(values)
    return {f"p{rank}": ordered[math.ceil(rank * len(ordered) / 100) - 1] if ordered else None
            for rank in (50, 95)}


def _summaries(samples: list[dict]) -> list[dict]:
    groups = defaultdict(list)
    for sample in samples:
        groups[(sample["group"], sample["change"], sample["cache"])].append(sample)
    summaries = []
    for (group, change, cache), rows in groups.items():
        phases = {}
        for phase in PHASES:
            records = [row["phases"][phase] for row in rows]
            successful = [item for item in records if item["outcome"] == "success"]
            phases[phase] = {"outcomes": dict(Counter(item["outcome"] for item in records)),
                             "successful_seconds": _quantiles([item["seconds"] for item in successful])}
        restores = Counter(row["phases"]["cache_restore"].get("cache_result") for row in rows)
        known = restores["hit"] + restores["miss"]
        summaries.append({"group": group, "change": change, "cache": cache, "samples": len(rows),
                          "cache_hits": restores["hit"], "cache_misses": restores["miss"],
                          "cache_hit_rate": restores["hit"] / known if known else None, "phases": phases})
    return summaries


def run(spec: dict, *, base: Path) -> dict:
    cases, timeout = _validate(spec, base)
    samples = [_sample(case, timeout) for case in cases]
    return {"schema_version": 1, "timeout_seconds": timeout, "samples": samples,
            "summaries": _summaries(samples)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("spec", type=Path, help="trusted JSON matrix of project directories and argv arrays")
    args = parser.parse_args(argv)
    try:
        result = run(json.loads(args.spec.read_text(encoding="utf-8")), base=args.spec.resolve().parent)
    except (ValueError, OSError, argparse.ArgumentTypeError) as error:
        parser.error(str(error))
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return int(any(phase["outcome"] not in ("success", "skipped")
                   for row in result["samples"] for phase in row["phases"].values()))


if __name__ == "__main__":
    sys.exit(main())
