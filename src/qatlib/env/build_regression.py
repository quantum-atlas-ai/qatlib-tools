"""Compare paired incremental_bench reports without executing their commands."""
from __future__ import annotations

import argparse
from collections import defaultdict
import json
import math
from pathlib import Path
import re
import statistics
import sys

from qatlib.env.incremental_bench import CACHES, CHANGES, INPUTS, PHASES

DIGEST = re.compile(r"[a-f0-9]{64}")


def _digest(value):
    return isinstance(value, str) and DIGEST.fullmatch(value)


def _positive(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and value > 0)


def _index(report):
    if not isinstance(report, dict) or report.get("schema_version") != 1:
        raise ValueError("expected a version 1 benchmark report")
    rows = report.get("samples")
    if not isinstance(rows, list) or not rows:
        raise ValueError("expected nonempty samples")
    samples = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("invalid benchmark row")
        name = row.get("name")
        if not isinstance(name, str) or not name or name in samples:
            raise ValueError("missing or duplicate benchmark case")
        group = row.get("group")
        if (not isinstance(group, str) or not group or row.get("cache") not in CACHES
                or row.get("change") not in CHANGES or not _digest(row.get("execution_sha256"))):
            raise ValueError(f"{name}: missing benchmark context, regenerate both reports")
        inputs = row.get("inputs_sha256")
        if (not isinstance(inputs, dict) or not _digest(inputs.get("lean-toolchain"))
                or not _digest(inputs.get("lake-manifest.json"))
                or not any(_digest(inputs.get(k)) for k in ("lakefile.lean", "lakefile.toml"))):
            raise ValueError(f"{name}: missing toolchain, dependency lock or Lake configuration")
        phases = row.get("phases")
        if not isinstance(phases, dict) or set(phases) != set(PHASES):
            raise ValueError(f"{name}: inconsistent phase inventory")
        for key, phase in phases.items():
            if not isinstance(phase, dict) or phase.get("phase") != key:
                raise ValueError(f"{name}: invalid {key} record")
            if phase.get("outcome") == "skipped":
                continue
            if (phase.get("outcome") != "success" or phase.get("returncode") != 0
                    or not _positive(phase.get("seconds"))):
                raise ValueError(f"{name}: {key} was unsuccessful or incomplete")
        restore = phases["cache_restore"]
        if row["cache"] == "exact_lock_restore" and (
                restore.get("outcome") != "success" or restore.get("cache_result") != "hit"
                or restore.get("output_truncated") is not False):
            raise ValueError(f"{name}: exact_lock_restore requires an explicit hit in an untruncated restore log")
        samples[name] = row
    return samples


def _context(row):
    return (row["group"], row["cache"], row["change"], row["execution_sha256"],
            tuple(row["inputs_sha256"].get(k) for k in INPUTS),
            tuple(k for k in PHASES if row["phases"][k]["outcome"] == "success"))


def _module_count(record, name):
    count = record.get("reported_built_modules")
    valid = type(count) is int and count >= 0 and type(record.get("output_truncated")) is bool
    if "built_stream" not in record:
        # Older reports observed only the diagnostic tail.
        valid = valid and not record["output_truncated"]
    else:
        stream = record["built_stream"]
        valid = (valid and record.get("stream_complete") is True
                 and isinstance(stream, dict) and stream.get("complete") is True
                 and type(stream.get("bytes")) is int and stream["bytes"] >= 0
                 and type(record.get("output_bytes")) is int and stream["bytes"] == record["output_bytes"]
                 and type(stream.get("events")) is int and count <= stream["events"] <= stream["bytes"]
                 and (count > 0 or stream["events"] == 0))
    if not valid:
        raise ValueError(f"{name}: missing or truncated build counts")
    return count


def compare(before, after, *, phase, max_time_ratio, max_rss_ratio=None,
            max_extra_modules=None, min_pairs=3):
    """Fail closed on unpaired or unsuccessful runs. Keep every observed ratio."""
    if phase not in ("lean_check", "lake_build"):
        raise ValueError("select lean_check or lake_build")
    if type(min_pairs) is not int or min_pairs < 1:
        raise ValueError("min_pairs must be positive")
    if not _positive(max_time_ratio) or (max_rss_ratio is not None and not _positive(max_rss_ratio)):
        raise ValueError("ratio ceilings must be finite and positive")
    if max_extra_modules is not None and (phase != "lake_build" or type(max_extra_modules) is not int
                                          or max_extra_modules < 0):
        raise ValueError("a module budget requires lake_build and a nonnegative integer")
    left, right = _index(before), _index(after)
    if set(left) != set(right):
        raise ValueError("case names differ between runs")
    grouped = defaultdict(list)
    signatures = {}
    for name, row in left.items():
        other = right[name]
        ctx = _context(row)
        group = ctx[:3]
        if ctx != _context(other) or ctx != signatures.setdefault(group, ctx):
            raise ValueError(f"{name}: group, lock, command, resource settings or phases differ")
        if phase not in ctx[-1]:
            raise ValueError(f"{name}: requested phase was skipped")
        a, b = row["phases"][phase], other["phases"][phase]
        pair = {"case": name, "time_ratio": b["seconds"] / a["seconds"]}
        if max_rss_ratio is not None:
            rss = [r.get("peak_rss_kib") for r in (a, b)]
            if not all(type(x) is int and x > 0 for x in rss):
                raise ValueError(f"{name}: missing peak RSS, enable measure_rss for both runs")
            pair["rss_ratio"] = rss[1] / rss[0]
        if max_extra_modules is not None:
            pair["extra_modules"] = _module_count(b, name) - _module_count(a, name)
        grouped[group].append(pair)
    results = []
    for (group, cache, change), rows in sorted(grouped.items()):
        if len(rows) < min_pairs:
            raise ValueError(f"{group}: fewer than {min_pairs} pairs")
        median = statistics.median(r["time_ratio"] for r in rows)
        peak = max(r["rss_ratio"] for r in rows) if max_rss_ratio is not None else None
        extra = max(r["extra_modules"] for r in rows) if max_extra_modules is not None else None
        passed = (median <= max_time_ratio and (peak is None or peak <= max_rss_ratio)
                  and (extra is None or extra <= max_extra_modules))
        results.append({"group": group, "cache": cache, "change": change, "pairs": rows,
                        "median_time_ratio": median, "worst_rss_ratio": peak,
                        "max_extra_modules": extra, "passed": passed})
    return {"schema_version": 1, "passed": all(r["passed"] for r in results),
            "phase": phase, "groups": results, "min_pairs": min_pairs,
            "max_time_ratio": max_time_ratio, "max_rss_ratio": max_rss_ratio,
            "max_extra_modules": max_extra_modules}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("--phase", required=True, choices=["lean_check", "lake_build"])
    parser.add_argument("--min-pairs", type=int, default=3)
    parser.add_argument("--max-time-ratio", required=True, type=float)
    parser.add_argument("--max-rss-ratio", type=float)
    parser.add_argument("--max-extra-modules", type=int)
    options = vars(parser.parse_args(argv))
    try:
        data = [json.loads(options.pop(k).read_text(encoding="utf-8")) for k in ("baseline", "candidate")]
        result = compare(*data, **options)
        print(json.dumps(result, sort_keys=True, allow_nan=False))
    except (OSError, ValueError, OverflowError) as error:
        print(str(error), file=sys.stderr)
        return 2
    return int(not result["passed"])


if __name__ == "__main__":
    raise SystemExit(main())
