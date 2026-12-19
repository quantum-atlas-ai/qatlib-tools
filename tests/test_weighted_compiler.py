"""Admission with different per-compiler memory within one fixed task budget."""
import os
from pathlib import Path
import subprocess
import sys
import time
import pytest
from qatlib.env import budget, compiler, resources


def test_config_and_estimator(tmp_path):
    settings = {"jobs": 6, "lean_threads": 2, "heavy_jobs": 1, "heavy_patterns": "Heavy",
                "heavy_job_slots": 3, "memory_budget": "36GiB"}
    config = resources.resolve_config(tmp_path, settings, env={})
    assert config.environment({})["QATLIB_HEAVY_JOB_SLOTS"] == "3"
    assert budget._resources(config, 6, 1, 0)[:2] == (36864, 6144)
    assert budget._resources(config, 1, 1, 0)[:2] == (18432, 6144)
    assert budget._resources(config, 4, 0, 0)[:2] == (24576, 6144)
    assert resources.resolve_config(tmp_path, env={}).values["heavy_job_slots"] == 1


@pytest.mark.parametrize("bad", [{"heavy_job_slots":0}, {"heavy_job_slots":True},
                                  {"heavy_job_slots":4}, {"memory_budget":"5GiB"}, {"heavy_patterns":""}])
def test_invalid(tmp_path, bad):
    with pytest.raises(ValueError):
        resources.resolve_config(tmp_path, {"jobs":3, "heavy_job_slots":2, "heavy_patterns":"H",
                                 "memory_budget":"12GiB", **bad}, env={})


@pytest.mark.skipif(os.name != "posix", reason="POSIX process locks")
def test_slots_are_released_on_exit_and_kill(tmp_path):
    real = tmp_path / "fixture"
    real.write_text(f"#!{sys.executable}\n" + """
import sys, pathlib, time
p = pathlib.Path(sys.argv[-1]).with_suffix('.active')
p.write_text(' '.join(sys.argv[1:3]))
time.sleep(60)
""")
    real.chmod(0o700)
    env = dict(os.environ, QATLIB_REAL_LEAN=str(real), QATLIB_REAL_SYSROOT=str(tmp_path),
               QATLIB_HEAVY_PATTERNS="Heavy", QATLIB_JOBS="3", QATLIB_HEAVY_JOBS="1",
               QATLIB_HEAVY_JOB_SLOTS="2", QATLIB_LEAN_THREADS="2",
               QATLIB_MEMORY_BUDGET="12GiB", QATLIB_HEAVY_LOCK_DIR=str(tmp_path / "slots"))
    processes = []
    def start(name):
        p = subprocess.Popen([sys.executable, compiler.__file__, name + ".lean"], cwd=tmp_path, env=env)
        processes.append(p)
        return p

    def wait_marker(name, limit):
        f = tmp_path / (name + ".active")
        end = time.monotonic() + 8
        while time.monotonic() < end:
            if f.is_file() and f.read_text():
                break
            time.sleep(.02)
        assert f.read_text() == f"-j2 -M{limit}"
    try:
        a = start("Heavy")
        wait_marker("Heavy", 8192)
        b = start("Small")
        wait_marker("Small", 4096)
        c = start("More")
        time.sleep(.4)
        assert c.poll() is None and not (tmp_path / "More.active").exists()
        b.terminate()
        b.wait(timeout=5)
        wait_marker("More", 4096)
        d = start("Heavy2")
        time.sleep(.4)
        assert d.poll() is None and not (tmp_path / "Heavy2.active").exists()
        a.kill()
        a.wait(timeout=5)
        wait_marker("Heavy2", 8192)
    finally:
        for p in processes:
            if p.poll() is None:
                p.kill()
            p.wait(timeout=5)
