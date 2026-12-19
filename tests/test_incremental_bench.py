import hashlib
import json
import os
import sys

import pytest

from qatlib.env import ci_phase, incremental_bench


def python(source):
    return [sys.executable, "-c", source]


def bench_case(**overrides):
    return {"name": "sample", "cwd": ".", "group": "named", "cache": "warm", "change": "proof_body",
            "commands": {"lake_build": python("print('✔ [2/4] Built Root.Leaf (89ms)')")}, **overrides}


def test_no_build_check_precedes_build_and_keeps_failure(tmp_path):
    (tmp_path / "lean-toolchain").write_bytes(b"leanprover/lean4:v4.35.0\n")
    report = incremental_bench.run({"schema_version": 1, "cases": [bench_case(commands={
        "prepare": python("from pathlib import Path; Path('lake-manifest.json').write_text('{}')"),
        "cache_restore": python("print('QATLIB_CACHE_RESULT hit')"),
        "lean_check": python("from pathlib import Path; assert not Path('built').exists(); raise SystemExit(4)"),
        "lake_build": python("from pathlib import Path; Path('built').touch(); "
                             "print('✔ [2/4] Built Root.Leaf (89ms)'); print('✔ [4/4] Built Root.Leaf:c.o (20ms)')"),
    })]}, base=tmp_path)
    row = report["samples"][0]
    assert row["inputs_sha256"]["lake-manifest.json"] == hashlib.sha256(b"{}").hexdigest()
    assert row["inputs_sha256"]["lakefile.toml"] is None
    assert row["phases"]["lean_check"]["returncode"] == 4
    assert row["phases"]["lake_build"]["reported_built_modules"] == 1
    summary = report["summaries"][0]
    assert summary["cache_hit_rate"] == 1
    assert summary["phases"]["lean_check"]["successful_seconds"] == {"p50": None, "p95": None}


def test_failed_restore_blocks_dependent_phases_and_hit_is_unknown(tmp_path):
    row = incremental_bench.run({"schema_version": 1, "cases": [bench_case(
        cache="exact_lock_restore", commands={"cache_restore": python("print('QATLIB_CACHE_RESULT hit'); exit(2)"),
                                             "lake_build": python("exit(0)")})]}, base=tmp_path)["samples"][0]
    assert row["phases"]["cache_restore"]["cache_result"] == "unknown"
    assert row["phases"]["lean_check"]["outcome"] == "skipped"
    assert row["phases"]["lake_build"]["outcome"] == "blocked"


@pytest.mark.parametrize("overrides", [{"cache": "unspecified"}, {"change": "ambiguous"},
                                         {"cache": "exact_lock_restore"}, {"commands": {"lake_build": "lake build"}},
                                         {"commands": {"unexpected": ["build"]}}])
def test_invalid_benchmark_case(tmp_path, overrides):
    with pytest.raises(ValueError):
        incremental_bench.run({"schema_version": 1, "cases": [bench_case(**overrides)]}, base=tmp_path)


def test_fingerprint_rejects_project_escape(tmp_path):
    with pytest.raises(ValueError, match="inside the project"):
        incremental_bench.run({"schema_version": 1, "cases": [bench_case(fingerprint_files=["../other"])]}, base=tmp_path)


def test_nearest_rank_quantiles():
    assert incremental_bench._quantiles(list(reversed(range(1, 21)))) == {"p50": 10, "p95": 19}


@pytest.mark.parametrize("linux_cgroup", [True, False])
def test_benchmark_resources_account_for_shared_inodes_and_observed_reuse(tmp_path, monkeypatch, linux_cgroup):
    worktrees = [tmp_path / name for name in ("a", "b")]
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "artifact").write_bytes(b"content")
    for worktree in worktrees:
        packages = worktree / ".lake" / "packages"
        packages.mkdir(parents=True)
        os.link(cache / "artifact", packages / "artifact")
    counters = iter([{"8:0": {"rbytes": 5}}, {"8:0": {"rbytes": 12, "wbytes": 10}}])
    monkeypatch.setattr(incremental_bench.resources, "cgroup_v2_sample", lambda: {
        "state": "available" if linux_cgroup else "unavailable", "io": next(counters) if linux_cgroup else None})
    spec = {"schema_version": 1, "cases": [bench_case(cwd="a", commands={
        "lake_build": python("print('QATLIB_REUSE_MODE native_cache')")},
        resource_paths={"worktrees": ["a", "b"], "lake_cache": "cache"})]}
    row = incremental_bench.run(spec, base=tmp_path)["samples"][0]
    metrics = json.loads(json.dumps(row["resources"]))
    assert metrics["reuse_mode"] == "native_cache" and metrics["reuse_observed"]
    assert metrics["files"]["total"]["unique_inode_bytes"] == 7
    assert metrics["files"]["total"]["nlink"] == {"3": 3}
    assert metrics["files"]["packages"]["logical_bytes"] == 14
    assert metrics["volumes"]["lake_cache"]["before"]["total_bytes"] > 0
    assert metrics["cgroup_v2"]["io_delta"] == ({"8:0": {"rbytes": 7}} if linux_cgroup else None)


def test_benchmark_cli_does_not_export_command_output(tmp_path, capsys):
    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps({"schema_version": 1, "cases": [bench_case(commands={
        "lean_check": python("print('token=EXAMPLE'); exit(5)")})]}))
    assert incremental_bench.main([str(spec)]) == 1
    output = capsys.readouterr()
    assert "EXAMPLE" not in output.out
    assert json.loads(output.out)["samples"][0]["phases"]["lean_check"]["outcome"] == "failed"


@pytest.mark.skipif(os.name != "posix", reason="CI checkout uses POSIX process groups")
def test_checkout_timeout_kills_descendant(tmp_path, capsys):
    child = "from pathlib import Path; import time; Path('started').touch(); time.sleep(0.8); Path('escaped').touch()"
    command = python(f"import subprocess, sys; subprocess.Popen([sys.executable, '-c', {child!r}]).wait()")
    assert ci_phase.main(["checkout", "--timeout", "0.6", "--cwd", str(tmp_path), "--", *command]) == 124
    output = json.loads(capsys.readouterr().out)
    assert output["phase"] == "checkout"
    assert output["outcome"] == "timeout"
    assert output["seconds"] < 1.5
    import time
    time.sleep(0.35)
    assert (tmp_path / "started").exists()
    assert not (tmp_path / "escaped").exists()


def test_command_launch_error(tmp_path):
    result = ci_phase.run_phase("checkout", [str(tmp_path / "does-not-exist")], cwd=tmp_path, timeout=1)
    assert result["outcome"] == "launch_error"
    assert result["returncode"] is None
