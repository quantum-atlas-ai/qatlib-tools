"""Verify dispatch headroom independently from Lean CPU and memory admission."""
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest
from qatlib.env import budget, compiler, resources, toolchain

SETTINGS = {"jobs": 6, "lean_threads": 2, "heavy_jobs": 1, "heavy_patterns": "Heavy",
            "heavy_job_slots": 3, "memory_budget": "36GiB"}


def test_worker_headroom_and_pool_budget(tmp_path):
    old = resources.resolve_config(tmp_path, SETTINGS, env={})
    new = resources.resolve_config(tmp_path, {**SETTINGS, "lake_lookahead": 3}, env={})
    assert compiler._lake_workers(old.environment({})) == 6
    env = new.environment({})
    assert compiler._lake_workers(env) == 9
    assert env["QATLIB_JOBS"] == "6" and env["QATLIB_LEAN_THREADS"] == "2"
    assert budget._resources(new, 12, 6, 0)[:2] == budget._resources(old, 12, 6, 0)[:2] == (36864, 6144)
    assert resources.resolve_config(tmp_path, env=env).values["lake_lookahead"] == 3
    assert resources.resolve_config(tmp_path, {"lake_lookahead": 0}, env=env).values["lake_lookahead"] == 0


@pytest.mark.parametrize("extra", [-1, 7, False, 2.5, "bad"])
def test_invalid_lookahead(tmp_path, extra):
    with pytest.raises(ValueError):
        resources.resolve_config(tmp_path, {**SETTINGS, "lake_lookahead": extra}, env={})


def test_lookahead_never_raises_unweighted_concurrency(tmp_path):
    with pytest.raises(ValueError, match="weighted compiler admission"):
        resources.resolve_config(tmp_path, {"jobs": 2, "lake_lookahead": 1}, env={})
    with pytest.raises(ValueError):
        compiler._lake_workers({"QATLIB_JOBS": "2", "QATLIB_LAKE_LOOKAHEAD": "1"})
    with pytest.raises(ValueError):
        compiler._lake_workers({"QATLIB_JOBS": "2", "QATLIB_LAKE_LOOKAHEAD": "-1"})


@pytest.mark.skipif(os.name != "posix", reason="POSIX compiler gate")
def test_six_heavy_submissions_leave_room_for_three_light_jobs(tmp_path, monkeypatch):
    # An executable test double holds slots until the test releases it.
    bindir = tmp_path / "tc/bin"
    bindir.mkdir(parents=True)
    lean = bindir / "lean"
    lean.write_text(f"#!{sys.executable}\n" + """
import os, pathlib, sys, time
p = pathlib.Path(sys.argv[-1]).with_suffix('.active')
p.write_text(' '.join(sys.argv[1:3]) + ' ' + os.environ['LEAN_NUM_THREADS'])
time.sleep(45)
""")
    lean.chmod(0o700)
    tc = toolchain.InstalledToolchain("test", bindir.parent, lean, bindir / "lake")
    monkeypatch.setattr(toolchain, "resolve_installed_toolchain", lambda project, env: tc)
    cfg = resources.resolve_config(tmp_path, {**SETTINGS, "lake_lookahead": 3}, env={})
    env = compiler.environment(tmp_path, cfg.environment({"PATH": os.environ["PATH"]}))
    assert env["LEAN_NUM_THREADS"] == "9"
    shim = Path(env["LEAN_SYSROOT"]) / "bin/lean"
    processes = []

    def submit(name):
        p = subprocess.Popen([shim, name + ".lean"], cwd=tmp_path, env=env)
        processes.append(p)
        return p

    def active(pattern, count, expected):
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            paths = list(tmp_path.glob(pattern))
            if len(paths) >= count and all(p.read_text() for p in paths):
                assert len(paths) == count and all(p.read_text() == expected for p in paths)
                return
            time.sleep(.02)
        pytest.fail(f"expected {count} active {pattern}")

    try:
        first = submit("Heavy0")
        active("Heavy*.active", 1, "-j2 -M18432 2")
        for i in range(1, 6):
            submit(f"Heavy{i}")
        for i in range(3):
            submit(f"Small{i}")
        active("Small*.active", 3, "-j2 -M6144 2")
        assert len(list(tmp_path.glob("Heavy*.active"))) == 1
        # Even a submission outside the dispatcher window cannot overcommit.
        extra = submit("Small3")
        time.sleep(.3)
        assert not (tmp_path / "Small3.active").exists() and extra.poll() is None
        processes[6].terminate()
        processes[6].wait(timeout=5)
        active("Small*.active", 4, "-j2 -M6144 2")
        first.kill()
        first.wait(timeout=5)
        active("Heavy*.active", 2, "-j2 -M18432 2")
    finally:
        for child in processes:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)


@pytest.mark.skipif(os.name != "posix", reason="POSIX compiler gate")
def test_real_lake_admits_ready_module_while_peers_queue(tmp_path):
    from qatlib.env import diagnostics, supervisor

    version = "leanprover/lean4:v4.35.0"
    prefix = diagnostics.toolchain_prefix(version, {"ELAN_HOME": os.environ["ELAN_HOME"]})
    if not (prefix / "bin/lake").is_file():
        pytest.skip("Lean 4.35.0 is not installed")
    (tmp_path / "lean-toolchain").write_text(version + "\n")
    (tmp_path / "lakefile.toml").write_text('name="Probe"\n[[lean_lib]]\nname="Probe"\n')
    parts = ["Heavy0", "Heavy1", "Heavy2", "Ready"]
    (tmp_path / "Probe.lean").write_text("".join(f"import Probe.{m}\n" for m in parts))
    (tmp_path / "Probe").mkdir()
    for m in parts:
        (tmp_path / f"Probe/{m}.lean").write_text(f"theorem {m}_ok : True := True.intro\n")

    # Synchronize the two admitted processes immediately before exec of real Lean.
    # Only a ready task can release the first heavy module.
    start = tmp_path / "admitted"
    start.write_text(f"#!{sys.executable}\n" + r"""
import os, pathlib, sys, time
base = pathlib.Path(__file__).parent
for param in sys.argv[1:]:
    if not param.endswith(".lean"):
        continue
    name = pathlib.Path(param).stem
    if name == 'Ready' or name.startswith('Heavy'):
        (base / (name + '.start')).touch()
        end = time.monotonic() + 20
        while not ((base / 'Ready.start').exists() and list(base.glob('Heavy*.start'))):
            if time.monotonic() > end:
                sys.exit('light module was blocked behind waiting heavy compilers')
            time.sleep(.02)
real = os.environ['PROBE_REAL']
os.execv(real, [real, *sys.argv[1:]])
""")
    start.chmod(0o700)
    cfg = resources.resolve_config(tmp_path, {**SETTINGS, "jobs": 3, "lean_threads": 1, "heavy_job_slots": 2,
                                              "lake_lookahead": 1, "memory_budget": "6GiB"}, env={})
    env = compiler.environment(tmp_path, cfg.environment(os.environ))
    env["PROBE_REAL"] = env["QATLIB_REAL_LEAN"]
    env["QATLIB_REAL_LEAN"] = str(start)
    proc = supervisor.run([str(prefix / "bin/lake"), "--no-cache", "build", "Probe"],
                          cwd=tmp_path, env=env, capture_output=True, text=True, timeout=90)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert {p.stem for p in tmp_path.glob("*.start")} == set(parts)
    assert (tmp_path / ".lake/build/lib/lean/Probe.olean").is_file()
