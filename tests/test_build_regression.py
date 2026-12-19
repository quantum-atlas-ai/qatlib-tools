"""Checks for paired comparisons, including bad inputs and false green results."""
from copy import deepcopy
import json
from pathlib import Path
import sys

import pytest

from qatlib.env import build_regression as gate
from qatlib.env import incremental_bench as bench


def fixture():
    samples = []
    for i in range(3):
        phases = {name: {"phase": name, "outcome": "skipped"} for name in bench.PHASES}
        phases["lake_build"] = {"phase": "lake_build", "outcome": "success", "returncode": 0,
                                "seconds": 4 + i, "reported_built_modules": 2, "peak_rss_kib": 100,
                                "output_truncated": False}
        samples.append({"name": str(i), "group": "fixture", "cache": "warm", "change": "proof_body",
                        "execution_sha256": "0"*64, "inputs_sha256": {k: "1"*64 for k in bench.INPUTS},
                        "phases": phases})
    return {"schema_version": 1, "samples": samples}


def evaluate(candidate, **opts):
    return gate.compare(fixture(), candidate, phase="lake_build", max_time_ratio=1.1, **opts)


def test_comparison_pairs_by_name_and_retains_slow_runs():
    after = fixture()
    after["samples"][0]["phases"]["lake_build"]["seconds"] = 16
    after["samples"].reverse()
    result = evaluate(after)
    assert result["passed"] and result["groups"][0]["median_time_ratio"] == 1
    assert result["groups"][0]["pairs"][0]["time_ratio"] == 4
    after["samples"][1]["phases"]["lake_build"]["seconds"] = 6
    assert not evaluate(after)["passed"]


def test_check_peak_and_module_budgets_on_every_run():
    after = fixture()
    first = after["samples"][0]["phases"]["lake_build"]
    first.update(peak_rss_kib=150, reported_built_modules=5)
    assert not evaluate(after, max_rss_ratio=1.2)["passed"]
    assert not evaluate(after, max_extra_modules=1)["passed"]
    assert evaluate(after, max_extra_modules=3, max_rss_ratio=1.5)["passed"]
    first.update(output_truncated=True)
    with pytest.raises(ValueError, match="truncated"):
        evaluate(after, max_extra_modules=5)
    first.pop("peak_rss_kib")
    with pytest.raises(ValueError, match="RSS"):
        evaluate(after, max_rss_ratio=2)


@pytest.mark.parametrize("edit", [
    lambda a: a.pop(),
    lambda a: a.append(deepcopy(a[0])),
    lambda a: a[0].update(execution_sha256="f"*64),
    lambda a: a[0].update(cache="cold"),
    lambda a: a[0]["inputs_sha256"].update({"lean-toolchain": "a"*64}),
    lambda a: a[0]["inputs_sha256"].pop("lake-manifest.json"),
    lambda a: a[0]["phases"]["lake_build"].update(outcome="skipped"),
    lambda a: a[0]["phases"]["cache_restore"].update(outcome="failed"),
    lambda a: a[0]["phases"]["lake_build"].update(seconds=float("nan")),
    lambda a: a[0]["phases"]["lake_build"].update(returncode=3),
])
def test_missing_mismatched_or_failed_samples_cannot_pass(edit):
    candidate = fixture()
    edit(candidate["samples"])
    with pytest.raises(ValueError):
        evaluate(candidate)


def test_cli_distinguishes_errors_and_regressions(tmp_path, capsys):
    base = tmp_path / "baseline.json"
    base.write_text(json.dumps(fixture()))
    args = [str(base), str(base), "--phase", "lake_build", "--max-time-ratio"]
    assert gate.main([*args, "1"]) == 0
    assert gate.main([*args, "0.8"]) == 1
    assert gate.main([*args, "nan"]) == 2
    assert gate.main([*args, "1", "--min-pairs", "4"]) == 2
    assert "fewer than" in capsys.readouterr().err


@pytest.mark.skipif(not sys.platform.startswith("linux") or not Path("/usr/bin/time").is_file(),
                    reason="GNU time needed for real peak RSS")
def test_memory_and_context_recorded_without_exporting_command(tmp_path, monkeypatch):
    for k in ("lean-toolchain", "lakefile.toml", "lake-manifest.json"):
        (tmp_path / k).write_text("fixed")
    spec = {"schema_version": 1, "measure_rss": True, "measure_storage": False, "cases": [{
        "name": "trial", "group": "sample", "cwd": ".", "cache": "warm", "change": "new_leaf",
        "commands": {"lean_check": [sys.executable, "-c", "print('private-input')"]}}]}
    a = bench.run(spec, base=tmp_path)
    assert "private-input" not in json.dumps(a)
    assert a["samples"][0]["resources"]["files"] is None
    assert a["samples"][0]["phases"]["lean_check"]["peak_rss_kib"] > 0
    monkeypatch.setenv("QATLIB_JOBS", "67")
    b = bench.run(spec, base=tmp_path)
    with pytest.raises(ValueError, match="settings"):
        gate.compare(a, b, phase="lean_check", max_time_ratio=2, min_pairs=1)
