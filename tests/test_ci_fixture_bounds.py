"""Offline guards against implicit toolchain installs, unbounded probes and parameter disclosure."""

import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

import pytest

from qatlib.env import supervisor, toolchain
from tests._ci_progress import location
from tests._toolchain_fixture import (
    LOCK,
    SLOT,
    fixture_command,
    install_fixture,
    real_tools,
)


def test_just_an_elan_shim_never_runs_a_probe(tmp_path, monkeypatch):
    home = tmp_path / "elan"
    (home / "bin").mkdir(parents=True)
    for name in ("lean", "lake", "elan"):
        file = home / "bin" / (name + (".exe" if sys.platform == "win32" else ""))
        file.write_bytes(b"proxy")
        file.chmod(0o700)
    monkeypatch.setattr(supervisor, "run", lambda *a, **kw: pytest.fail("attempted an Elan invocation"))
    with pytest.raises(unittest.SkipTest, match="not preinstalled"):
        real_tools(tmp_path, {"ELAN_HOME": str(home), "PATH": str(home / "bin")})
    assert (tmp_path / "lean-toolchain").read_text().strip() == LOCK


def test_incomplete_slot_cannot_be_misreported_as_unavailable(tmp_path, monkeypatch):
    home = tmp_path / "elan"
    (home / "toolchains" / SLOT).mkdir(parents=True)
    monkeypatch.setattr(supervisor, "run", lambda *a, **kw: pytest.fail("incomplete toolchain executed"))
    with pytest.raises(toolchain.ToolchainMissing, match="incomplete"):
        real_tools(tmp_path, {"ELAN_HOME": str(home), "PATH": ""})


def test_fixture_uses_exact_real_program_and_shared_deadline(tmp_path, monkeypatch):
    home = tmp_path / "elan"
    slot = install_fixture(home)
    deadline = time.monotonic() + 60
    used = []

    def observe(command, **kwargs):
        used.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(supervisor, "run", observe)
    installed, env = real_tools(
        tmp_path, {"ELAN_HOME": str(home), "QATLIB_STAGE_DEADLINE": str(deadline), "PATH": str(home / "bin")}
    )
    assert installed.root == slot.resolve()
    assert env["PATH"].split(os.pathsep)[0] == str(slot.resolve() / "bin")
    assert env["ELAN_TOOLCHAIN"] == LOCK
    assert float(env["QATLIB_STAGE_DEADLINE"]) == deadline
    fixture_command(["lake", "resolve-deps"], cwd=tmp_path, env=env, check=True)
    ((argv, kwargs),) = used
    assert argv == [str(installed.lake), "resolve-deps"]
    assert kwargs["timeout"] == 120 and kwargs["check"]


def test_timeout_is_a_failure_and_does_not_echo_parameters(tmp_path, monkeypatch):
    def expired(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(supervisor, "run", expired)
    with pytest.raises(AssertionError, match="deadline") as error:
        fixture_command(["tool", "opaque_sensitive_value"], cwd=tmp_path, env={})
    assert "opaque_sensitive_value" not in str(error.value)


def test_progress_does_not_include_node_ids_or_arguments(tmp_path):
    obj = SimpleNamespace(path=Path("secret/path/test_group.py"), location=("secret/root", 31, "bad[param]"))
    assert location(obj) == "test_group.py:32"
    obj.path = Path("unsafe\n::log::secrets.py")
    assert location(obj) == "test:32"
    root = Path(__file__).resolve().parents[1]
    (tmp_path / "test_progress.py").write_text(
        "import pytest\n@pytest.mark.parametrize('n',[1,2],ids=['payload_A','payload_B'])\n"
        "def test_example(n): assert n > 0\n",
        encoding="utf-8",
    )
    env = {
        **os.environ,
        "PYTHONPATH": str(root),
        "QATLIB_TEST_PROGRESS": "1",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
    }
    env.pop("PYTEST_ADDOPTS", None)
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "tests.conftest", "test_progress.py"],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    assert "[case 1/2] test_progress.py:" in result.stdout
    assert "[case 2/2] test_progress.py:" in result.stdout
    assert "payload_" not in result.stdout + result.stderr


@pytest.mark.skipif(os.name != "posix", reason="POSIX compiler overlay")
def test_trace_fixture_bounds_the_exact_probe_before_build(tmp_path, monkeypatch):
    from tests.migrated_dev.test_migrated_dev_lean_env_compiler import CompilerTests

    home = tmp_path / "elan"
    slot = install_fixture(home)
    monkeypatch.setenv("ELAN_HOME", str(home))
    observed = []

    def expire(argv, **kwargs):
        observed.append((argv, kwargs["timeout"]))
        assert (kwargs["cwd"] / "lean-toolchain").read_text().strip() == LOCK
        assert kwargs["env"]["ELAN_TOOLCHAIN"] == LOCK
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(supervisor, "run", expire)
    case = CompilerTests("test_real_lake_dephash_is_identical_native_and_runtime_thread_counts")
    result = case.run()
    assert observed == [([str(slot.resolve() / "bin/lean"), "--version"], 15)]
    assert not result.skipped and len(result.errors) == 1
    assert "TimeoutExpired" in result.errors[0][1]
