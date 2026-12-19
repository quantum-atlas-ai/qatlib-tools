"""Exercise the benchmark gate with Python doubles and explicit cache outcomes."""
from copy import deepcopy

import pytest

from qatlib.env import build_regression as gate
from qatlib.env import incremental_bench as bench


def trial(tmp_path, monkeypatch):
    for name in ("lean-toolchain", "lakefile.toml", "lake-manifest.json"):
        (tmp_path / name).write_text("same")
    case = dict(name="a", group="test", project=tmp_path, cache="exact_lock_restore",
                commands={"cache_restore": ["fixture"], "lake_build": ["fixture"]}, fingerprint_files=[],
                resource_paths={}, change="leaf_edit", measure_rss=False, measure_storage=False)

    def run(name, *args, **kwargs):
        return dict(phase=name, returncode=0, outcome="success", cache_result="hit",
                    seconds=1, reported_built_modules=0, output_truncated=False)

    monkeypatch.setattr(bench, "run_phase", run)
    monkeypatch.setattr(bench, "_volume_samples", lambda _: {})
    monkeypatch.setattr(bench.resources, "cgroup_v2_sample", lambda: {"io": None})
    return dict(schema_version=1, samples=[bench._sample(case, 5)])


def compare(a, b):
    return gate.compare(a, b, phase="lake_build", max_time_ratio=1.1, min_pairs=1)


@pytest.mark.parametrize("patch", [
    {"cache_result": "miss"}, {"cache_result": "unknown"}, {"cache_result": None},
    {"outcome": "skipped"}, {"output_truncated": True}])
def test_restore_needs_observed_hit(tmp_path, monkeypatch, patch):
    sample = trial(tmp_path, monkeypatch)
    assert compare(sample, sample)["passed"]
    candidate = deepcopy(sample)
    candidate["samples"][0]["phases"]["cache_restore"].update(patch)
    with pytest.raises(ValueError, match="explicit hit"):
        compare(sample, candidate)


@pytest.mark.parametrize("key", ["QATLIB_PROFILE", "QATLIB_POOL_CPU", "qatlib.toml", ".qatlib-env.local.toml"])
def test_changed_runtime_settings_cannot_pass(tmp_path, monkeypatch, key):
    base = trial(tmp_path, monkeypatch)
    if key.startswith("QATLIB_"):
        monkeypatch.setenv(key, "3")
    else:
        (tmp_path / key).write_text("jobs=3\n")
    with pytest.raises(ValueError, match="resource settings"):
        compare(base, trial(tmp_path, monkeypatch))
