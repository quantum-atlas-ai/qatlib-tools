"""Full-stream module accounting for logs larger than the retained diagnostic tail."""
from copy import deepcopy
import json
import sys

import pytest

from qatlib.env import build_regression as gate, ci_phase, incremental_bench as bench


def test_split_markers_duplicates_and_unterminated_final_line():
    log = ("✔ [1/5] Built Hidden.Alpha (21ms)\r\n"
           "[2/5] Built Hidden.Alpha\n"
           "[3/5] Built Hidden.Alpha:c.o (0.1s)\n"
           "[4/5] Replayed Hidden.Beta\n"
           "[5/5] Built Hidden.Gamma (1.2s)").encode()
    for stride in [1, 7, len(log)]:
        counter = bench._BuildCounts()
        for i in range(0, len(log), stride):
            counter.feed(log[i:i + stride])
        assert counter.result() == {"reported_built_modules": 2,
                                    "built_stream": {"complete": True, "bytes": len(log), "events": 3}}


def test_large_process_log_compares_whole_stream(tmp_path):
    for name in ("lake-manifest.json", "lean-toolchain", "lakefile.toml"):
        (tmp_path / name).write_text("fixed")
    command = [sys.executable, "-c",
               "from pathlib import Path\n"
               "if Path('changed').exists(): print('[1/8] Built Hidden.New')\n"
               "print('[2/8] Built Hidden.Base')\n"
               "print('noise\\n'*40000)\n"
               "print('[7/8] Built Hidden.Base')\n"
               "print('[8/8] Built Hidden.Final')"]
    spec = {"schema_version": 1, "measure_storage": False, "cases": [
        {"name": "trial", "group": "test", "cwd": ".", "change": "proof_body",
         "cache": "warm", "commands": {"lake_build": command}}]}
    left = bench.run(spec, base=tmp_path)
    (tmp_path / "changed").touch()
    right = bench.run(spec, base=tmp_path)
    observed = right["samples"][0]["phases"]["lake_build"]
    assert observed["output_truncated"] is True
    assert observed["built_stream"] == {"complete": True, "events": 4, "bytes": observed["output_bytes"]}
    assert observed["reported_built_modules"] == 3
    assert "Hidden" not in json.dumps(right)
    result = gate.compare(left, right, phase="lake_build", min_pairs=1, max_time_ratio=100, max_extra_modules=0)
    assert result["groups"][0]["max_extra_modules"] == 1
    assert result["passed"] is False
    assert gate.compare(left, left, phase="lake_build", min_pairs=1, max_time_ratio=1,
                        max_extra_modules=0)["passed"] is True
    for value in ({"complete": False}, {"bytes": observed["output_bytes"]-1},
                  {"events": 2}, {"bytes": True}, {"events": False}):
        broken = deepcopy(observed)
        broken["built_stream"].update(value)
        with pytest.raises(ValueError, match="truncated"):
            gate._module_count(broken, "trial")


def test_overflow_cannot_claim_a_complete_count(monkeypatch):
    monkeypatch.setattr(bench._BuildCounts, "MAX_MODULES", 1)
    monkeypatch.setattr(bench._BuildCounts, "MAX_LINE", 50)
    for line in (b"a" * 51, b"[1/2] Built One\n[2/2] Built Two\n"):
        counter = bench._BuildCounts()
        counter.feed(line)
        result = counter.result()
        assert result["built_stream"]["complete"] is False
        assert result["reported_built_modules"] is None
        with pytest.raises(ValueError, match="truncated"):
            gate._module_count(dict(result, output_bytes=len(line), output_truncated=False), "trial")


def test_chunk_observer_error_drains_pipe_and_fails_phase(tmp_path):
    def broken(chunk):
        raise ValueError("private-data")

    result = ci_phase.run_phase("lake_build", [sys.executable, "-c", "print('x'*500000)"], cwd=tmp_path,
                                timeout=20, observe_chunk=broken)
    assert result["outcome"] == "capture_failed"
    assert result["output_bytes"] >= 500000
    assert "private-data" not in json.dumps(result)


def test_failed_build_keeps_observed_count_but_fails_gate(tmp_path):
    for name in ("lean-toolchain", "lake-manifest.json", "lakefile.toml"):
        (tmp_path / name).write_text("pinned")
    command = [sys.executable, "-c", "print('[1/2] Built First'); print('abc\\n'*50000); exit(1)"]
    report = bench.run({"schema_version": 1, "cases": [{"name": "broken", "cwd": ".", "group": "test",
                       "change": "proof_body", "cache": "warm", "commands": {"lake_build": command}}]}, base=tmp_path)
    row = report["samples"][0]["phases"]["lake_build"]
    assert row["outcome"] == "failed" and row["output_truncated"] is True
    assert row["stream_complete"] is True and row["reported_built_modules"] == 1
    with pytest.raises(ValueError, match="unsuccessful"):
        gate.compare(report, report, phase="lake_build", min_pairs=1, max_time_ratio=1, max_extra_modules=0)
