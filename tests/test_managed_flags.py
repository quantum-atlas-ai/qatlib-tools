"""Check final compiler argv without running a compiler."""
import os
import sys
from unittest.mock import Mock

import pytest
from qatlib.env import compiler


@pytest.mark.parametrize("tail", [
    ["--run", "Cli.lean", "-j", "payload", "-M", "data"],
    ["--", "Cli.lean", "--threads", "data"],
])
def test_normalize_all_spellings_and_preserve_program_tail(tail):
    argv = ["lean", "-j7", "--threads=8", "--memory=9000", "-M", "8192",
            "--threads", "5", "--memory", "9999", "-M9998", "-q", *tail]
    assert compiler.compiler_command(argv, jobs=2, memory_mib=4096) == [
        "lean", "-q", "-j", "2", "-M", "4096", *tail]


@pytest.mark.parametrize("argv", [["-j"], ["-M", "--run"], ["--threads="], ["--memory", "no"]])
def test_missing_or_invalid_setting_fails_cleanly(argv):
    with pytest.raises(ValueError, match="numeric"):
        compiler.compiler_command(["lean", *argv])


def test_overlay_enforces_one_resource_pair(monkeypatch):
    for key, value in {"QATLIB_REAL_LEAN": "lean", "QATLIB_REAL_SYSROOT": "/unused",
                       "QATLIB_LEAN_THREADS": "2", "QATLIB_JOBS": "3", "QATLIB_MEMORY_BUDGET": "12GiB",
                       "QATLIB_HEAVY_PATTERNS": ""}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(sys, "argv", ["lean", "-j8", "--threads=7", "--memory", "9000", "A.lean"])
    execute = Mock()
    monkeypatch.setattr(os, "execve", execute)
    compiler.main()
    assert execute.call_args.args[1] == ["lean", "-j2", "-M4096", "A.lean"]
