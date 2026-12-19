"""Public run admission, resource control and process lifecycle."""

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import Mock

import psutil
import pytest

from qatlib.cli import main
from qatlib.env import github_transport, pool, prepare, resources, runner_maintenance, supervisor, workspace
from qatlib.env.backends import linux, windows
from qatlib.locations import pool_paths
from tests._toolchain_fixture import SLOT, toolchain_env


LINUX = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux scope or process guardian")
WINDOWS = pytest.mark.skipif(os.name != "nt", reason="native Windows Job Objects")
USER_RUNTIME = os.environ.get("XDG_RUNTIME_DIR")


@pytest.fixture
def host(monkeypatch, tmp_path):
    monkeypatch.setenv("QATLIB_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(resources, "probe_resources", lambda: resources.HostResources(
        20 * resources.GIB, 16 * resources.GIB, 8, 8, 16 * resources.GIB,
    ))


@pytest.fixture
def linux_scope(monkeypatch, host):
    # Leave the actual supervisor and pool in place on machines without a
    # systemd user manager. The kernel checks have their own tests below.
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/unused")
    if not sys.platform.startswith("linux"):
        monkeypatch.setattr(workspace, "sys", SimpleNamespace(platform="linux", stderr=sys.stderr, exc_info=sys.exc_info))
    monkeypatch.setattr(linux, "checked_scope", lambda argv, *args, **kwargs: argv)


@pytest.mark.parametrize("arguments", [[], ["echo", "hi"], ["--"], ["--", ""],
    ["--cpu", "0", "--", "echo"], ["--cpu", "1.5", "--", "echo"],
    ["--memory-mib", "2047", "--", "echo"], ["--timeout", "0", "--", "echo"],
    ["--timeout", "nan", "--", "echo"], ["--timeout", "inf", "--", "echo"],
    ["--wait-admission", "-1", "--", "echo"], ["--json", "--", "echo"],
])
def test_invalid_cli_never_launches(monkeypatch, arguments, capsys):
    launch = Mock()
    monkeypatch.setattr(workspace, "run_bounded", launch)
    with pytest.raises(SystemExit) as failure:
        main(["run", *arguments])
    assert failure.value.code == 2 and not capsys.readouterr().out
    launch.assert_not_called()


@pytest.mark.parametrize("argv, remedy", [(["lake", "build"], "qatlib build"),
    (["lake.exe", "--dir", "build", "build", "--jobs", "2"], "qatlib build"),
    (["lake", "--no-build", "lint"], "qatlib check --lint"),
    (["lake", "--", "test"], "qatlib check --test"),
])
def test_explicit_lake_gates_redirect_to_existing_commands(argv, remedy, capsys):
    with pytest.raises(SystemExit) as failure:
        main(["run", "--", *argv])
    assert failure.value.code == 2
    assert remedy in capsys.readouterr().err


@pytest.mark.parametrize("program", ["lean", "lake.exe"])
def test_direct_lean_without_lock_is_missing_toolchain(tmp_path, program, capsys):
    assert main(["run", "-C", str(tmp_path), "--", program, "--version"]) == 78
    assert "toolchain_missing" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [["lake", "env", "bash", "driver.sh", "--"],
                                  ["lake", "build", "Example"], ["my-custom-driver", "--json"]])
@pytest.mark.parametrize("profile,heavy_jobs", [(None, "2"), ("other", "3")])
@pytest.mark.skipif(os.name != "posix", reason="POSIX compiler overlay")
def test_locked_runtime_is_shared_and_local(tmp_path, monkeypatch, linux_scope, argv, profile, heavy_jobs):
    toolchain = toolchain_env(tmp_path, tmp_path / "elan")
    monkeypatch.setenv("ELAN_HOME", toolchain["ELAN_HOME"])
    monkeypatch.setenv(github_transport.KEY, "https://mirror.example/")
    (tmp_path / "qatlib.toml").write_text('schema=1\n[defaults]\nprofile="chosen"\n'
        '[profiles.chosen]\nheavy_jobs=2\n[profiles.other]\nheavy_jobs=3\n')
    if argv[0] == "lake":
        (tmp_path / "lake-manifest.json").write_text(json.dumps({"packages": [
            {"name": "mathlib", "type": "git", "url": "https://github.com/leanprover-community/mathlib4.git", "rev": "a" * 40}
        ]}))
    for module, name in ((prepare, "prepare"), (github_transport, "cached_repo"), (workspace, "command_environment")):
        monkeypatch.setattr(module, name, Mock(side_effect=AssertionError(f"implicit {name}")))
    def check(child, *, cwd, env, timeout, **kwargs):
        assert child == argv and cwd == tmp_path and timeout == 300
        assert env["QATLIB_JOBS"] == "1" and env["QATLIB_LEAN_THREADS"] == "1"
        assert env["QATLIB_MEMORY_BUDGET"] == str(4 * resources.GIB)
        assert env["QATLIB_HEAVY_JOBS"] == heavy_jobs
        assert env["LAKE_ARTIFACT_CACHE"] == "true" and Path(env["LAKE_CACHE_DIR"]).is_dir()
        assert Path(env["QATLIB_REAL_SYSROOT"]) == tmp_path / "elan/toolchains" / SLOT
        assert env["LAKE_OVERRIDE_LEAN"] == "true" and (Path(env["LEAN_SYSROOT"]) / "bin/lean").is_file()
        assert "LAKE_PKG_URL_MAP" not in env and "QATLIB_STAGE_DEADLINE" not in env
        return subprocess.CompletedProcess(child, 7)

    monkeypatch.setattr(supervisor, "run", check)
    options = ["--profile", profile] if profile else []
    assert main(["run", "--project", str(tmp_path), *options, "--", *argv]) == 7
    assert not (tmp_path / ".lake/packages/mathlib").exists()


@LINUX
@pytest.mark.parametrize("managed", [False, True])
def test_real_linux_scope_preserves_argv_streams_and_status(tmp_path, host, monkeypatch, capfdbinary, managed):
    if not USER_RUNTIME or not linux.systemd_available({**os.environ, "XDG_RUNTIME_DIR": USER_RUNTIME}):
        pytest.skip("requires a systemd user manager with delegated controllers")
    monkeypatch.setenv("XDG_RUNTIME_DIR", USER_RUNTIME)
    monkeypatch.setenv("QATLIB_VERBATIM", "expanded")
    tenant_check = ""
    leaves_runner_slice = False
    if managed:
        monkeypatch.setenv(runner_maintenance.ACTIVITY_ENV, str(tmp_path / "activity.lock"))
        parent = next(path for path in linux._cgroup_path().parents if path.name.endswith(".slice"))
        # Hosted CI can run the agent in a system service even when its user
        # manager has matching slice names. Check the kernel paths themselves.
        membership = subprocess.check_output(["systemd-run", "--user", "--scope", "--quiet",
            f"--slice={parent.name}", "--", "cat", "/proc/self/cgroup"], text=True, timeout=5)
        relative = next(line[3:] for line in membership.splitlines() if line.startswith("0::/"))
        probe = Path("/sys/fs/cgroup") / relative.lstrip("/")
        leaves_runner_slice = parent not in probe.parents
        tenant_check = f"assert Path({str(parent)!r}) in group.parents; "
    payload = ["a b", "", "--", "--json", "${QATLIB_VERBATIM}", "$QATLIB_VERBATIM", "'|&"]
    script = ("from pathlib import Path; import json,sys; "
              f"assert Path.cwd() == Path({str(tmp_path)!r}); "
              "scope=Path('/proc/self/cgroup').read_text().strip().split(':',2)[2]; "
              "group=Path('/sys/fs/cgroup')/scope.lstrip('/'); "
              f"{tenant_check}"
              "assert (group/'memory.max').read_text().strip() == '2147483648'; "
              "assert (group/'memory.swap.max').read_text().strip() == '0'; "
              "quota,period=map(int,(group/'cpu.max').read_text().split()); assert quota == 2*period; "
              "sys.stdout.buffer.write(sys.stdin.buffer.read()+json.dumps(sys.argv[1:]).encode()); "
              "sys.stderr.write('child stderr'); sys.exit(37)")
    data = tmp_path / "stdin"
    data.write_bytes(b"\xff\x00\n")
    restore_fd = os.dup(0)
    try:
        with data.open("rb") as stream:
            os.dup2(stream.fileno(), 0)
            assert main(["run", "-C", str(tmp_path), "--cpu", "2", "--memory-mib", "2048", "--",
                         sys.executable, "-c", script, *payload]) == (1 if leaves_runner_slice else 37)
    finally:
        os.dup2(restore_fd, 0)
        os.close(restore_fd)
    output = capfdbinary.readouterr()
    if leaves_runner_slice:
        assert not output.out
        assert b"user scope would leave the Runner's parent slice" in output.err
        return
    assert output.out == data.read_bytes() + json.dumps(payload).encode()
    assert b"RESOURCE_CONTROL Linux systemd user scope" in output.err and output.err.endswith(b"child stderr")


def test_run_refuses_outer_shared_cgroup_and_darwin(tmp_path, host, monkeypatch, capsys):
    launch = Mock()
    monkeypatch.setattr(supervisor, "run", launch)
    monkeypatch.setattr(linux, "enclosing_cgroup_limits", Mock(return_value={"kind": "enclosing_cgroup_v2"}))
    for platform, detail in (("linux", "systemd user scope"), ("darwin", "unavailable on this platform")):
        monkeypatch.setattr(workspace, "sys", SimpleNamespace(platform=platform, stderr=sys.stderr))
        assert main(["run", "-C", str(tmp_path), "--", "ignored"]) == 1
        assert detail in capsys.readouterr().err
    launch.assert_not_called()


@LINUX
def test_workload_signal_is_preserved(tmp_path, linux_scope):
    assert main(["run", "-C", str(tmp_path), "--", sys.executable, "-c",
                 "import os,signal; os.kill(os.getpid(), signal.SIGTERM)"]) == 143


@pytest.mark.parametrize("bad_limit", ["memory.max", "memory.swap.max", "cpu.max", "placement", "parent_limit", "timer"])
def test_scope_verifies_live_membership_and_limits_before_exec(tmp_path, monkeypatch, bad_limit):
    source = tmp_path / "tenant.slice/runner.service"
    source.mkdir(parents=True)
    unit = "qatlib-run-1.scope"
    scope = (tmp_path if bad_limit == "placement" else source.parent) / unit
    scope.mkdir()
    for key, good in {"memory.max": str(2 * resources.GIB), "memory.swap.max": "0", "cpu.max": "200000 100000"}.items():
        (scope / key).write_text("max" if key == bad_limit else good)
    if bad_limit == "parent_limit":
        (source / "cpu.max").write_text("100000 100000")
    monkeypatch.setattr(linux, "_cgroup_path", lambda: scope)
    monkeypatch.setattr(linux.subprocess, "check_output", Mock(return_value=b't 6000000\ns "control-group"\n'))
    start = Mock()
    monkeypatch.setattr(linux.os, "execvp", start)
    with pytest.raises(ValueError):
        linux._launch([unit, str(source), str(source.parent), str(2 * resources.GIB), "2", "3000000", "busctl", "never"])
    start.assert_not_called()


@LINUX
def test_build_and_run_share_pool_and_run_cannot_raise_it(tmp_path, linux_scope, monkeypatch, capsys):
    monkeypatch.setenv("QATLIB_POOL_BUDGET_MIB", "4096")
    monkeypatch.setenv("QATLIB_POOL_CPU", "1")
    env = {**os.environ, "QATLIB_JOBS": "1", "QATLIB_LEAN_THREADS": "1"}
    monkeypatch.setattr(workspace, "_backend_command", lambda command, *args, **kwargs: command)

    def while_build_is_running(command, **kwargs):
        assert command == ["build-fixture"]
        assert main(["run", "-C", str(tmp_path), "--wait-admission", "0", "--", "never"]) == 75
        assert main(["run", "-C", str(tmp_path), "--memory-mib", "4097", "--", "never"]) == 1
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(supervisor, "run", while_build_is_running)
    workspace._managed_child(["build-fixture"], cwd=tmp_path, env=env, building=True)
    stderr = capsys.readouterr().err
    assert '"exit_code": 75' in stderr and 'pool=4096MiB/1cpu' in stderr
    assert pool.Pool(state_dir=pool_paths(env)[2]).status()["used_cpu"] == 0


@LINUX
@pytest.mark.parametrize("finish, code", [("exit", 0), ("timeout", 124), ("cancel", 143), ("lease", 1)])
def test_linux_run_reaps_detached_descendants(tmp_path, linux_scope, monkeypatch, capsys, finish, code):
    marker = tmp_path / "leaf"
    leaf = "import os,sys,time; open(sys.argv[1],'w').write(str(os.getpid())); time.sleep(30)"
    workload = ("import subprocess,sys,time; from pathlib import Path; "
                f"subprocess.Popen([sys.executable,'-c',{leaf!r},sys.argv[1]],start_new_session=True); "
                "\nwhile not Path(sys.argv[1]).exists() or not Path(sys.argv[1]).stat().st_size: time.sleep(.01)\n"
                f"time.sleep({0 if finish == 'exit' else 30})")
    if finish == "lease":
        original = pool.Pool.__init__

        def short_lease(self, **kwargs):
            original(self, ttl=3, **kwargs)

        def heartbeat(self, lease):
            if marker.exists():
                raise RuntimeError("lease disappeared")

        monkeypatch.setattr(pool.Pool, "__init__", short_lease)
        monkeypatch.setattr(pool.Pool, "heartbeat", heartbeat)
    if finish == "cancel":
        update = supervisor._Tree.update
        cancelled = False

        def cancel_when_running(tree):
            nonlocal cancelled
            if not cancelled and marker.exists() and marker.stat().st_size:
                cancelled = True
                os.kill(os.getpid(), signal.SIGTERM)
            return update(tree)

        monkeypatch.setattr(supervisor._Tree, "update", cancel_when_running)
    if finish == "timeout":
        monkeypatch.setenv("QATLIB_STAGE_DEADLINE", str(time.monotonic() + 2))
    assert main(["run", "-C", str(tmp_path), "--timeout", "12", "--",
                 sys.executable, "-c", workload, str(marker)]) == code
    assert not psutil.pid_exists(int(marker.read_text()))
    assert pool.Pool(state_dir=pool_paths()[2]).status()["used_cpu"] == 0
    if finish == "lease":
        assert "QATLIB_LEASE_LOST lease disappeared" in capsys.readouterr().err


@LINUX
def test_runner_lock_covers_execution_and_cleanup(tmp_path, linux_scope, monkeypatch):
    activity = tmp_path / "activity.lock"
    monkeypatch.setenv(runner_maintenance.ACTIVITY_ENV, str(activity))
    cleanup = supervisor._Tree.cleanup
    checked = False

    def clean_while_locked(tree, grace):
        nonlocal checked
        with pytest.raises(runner_maintenance.Deferred), runner_maintenance._lock(activity, os.geteuid()):
            pytest.fail("maintenance acquired the lock before cleanup")
        checked = True
        cleanup(tree, grace)

    monkeypatch.setattr(supervisor._Tree, "cleanup", clean_while_locked)
    assert main(["run", "-C", str(tmp_path), "--", sys.executable, "-c", "pass"]) == 0
    with runner_maintenance._lock(activity, os.geteuid()):
        assert checked


@WINDOWS
@pytest.mark.parametrize("attached", [True, False])
def test_native_job_gate_prevents_start_until_attached(tmp_path, host, monkeypatch, attached):
    marker = tmp_path / "pid"
    original = windows.JobObject.attach_pid

    def attach(job, pid):
        time.sleep(0.15)
        assert not marker.exists()
        return attached and original(job, pid)

    monkeypatch.setattr(windows.JobObject, "attach_pid", attach)
    script = ("import subprocess,sys; from pathlib import Path; "
              "p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)']); "
              "Path(sys.argv[1]).write_text(str(p.pid)); sys.exit(37)")
    assert main(["run", "-C", str(tmp_path), "--", sys.executable, "-c", script, str(marker)]) == (37 if attached else 1)
    if attached:
        try:
            psutil.Process(int(marker.read_text())).wait(timeout=3)
        except psutil.NoSuchProcess:
            pass
    else:
        assert not marker.exists()


@WINDOWS
def test_native_windows_cli_preserves_unsigned_exit_status(tmp_path, host):
    status = 0xC000013A
    entrypoint = "from qatlib.cli import main; raise SystemExit(main())"
    command = [sys.executable, "-c", entrypoint, "run", "-C", str(tmp_path), "--memory-mib", "2048", "--",
               sys.executable, "-c", f"from _winapi import ExitProcess; ExitProcess({status})"]
    result = subprocess.run(command, capture_output=True, timeout=20)
    assert result.returncode == status, result.stderr


def test_windows_heavy_patterns_are_rejected_even_for_custom_driver(tmp_path, host, monkeypatch, capsys):
    monkeypatch.setattr(workspace, "sys", SimpleNamespace(platform="win32", stderr=sys.stderr))
    monkeypatch.setenv("QATLIB_HEAVY_PATTERNS", "*.Heavy.*")
    launch = Mock()
    monkeypatch.setattr(supervisor, "run", launch)
    assert main(["run", "-C", str(tmp_path), "--", "custom-driver"]) == 1
    assert "cannot enforce heavy_patterns" in capsys.readouterr().err
    launch.assert_not_called()
