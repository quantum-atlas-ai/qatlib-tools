import argparse
import json
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from qatlib.env import preflight_network, runner_preflight


@pytest.fixture
def hierarchy(tmp_path):
    if os.name != "posix":
        pytest.skip("Linux cgroup mountinfo uses POSIX paths")
    proc = tmp_path / "proc"
    (proc / "self").mkdir(parents=True)
    (proc / "1").mkdir()
    (proc / "sys/kernel").mkdir(parents=True)
    (proc / "1/comm").write_text("systemd\n")
    (proc / "sys/kernel/osrelease").write_text("6.6-microsoft-standard-WSL2\n")
    (proc / "meminfo").write_text("SwapTotal:     1024 kB\nSwapFree:       512 kB\n")
    root = tmp_path / "cgroup with spaces"
    parent = root / "service"
    leaf = parent / "job"
    leaf.mkdir(parents=True)
    (proc / "self/cgroup").write_text("0::/service/job\n")
    mount = root.as_posix().replace(" ", r"\040")
    (proc / "self/mountinfo").write_text(f"20 1 0:1 / {mount} rw - cgroup2 cgroup2 rw\n")
    for name, outer, inner in [("memory.max", "4294967296", "max"), ("cpu.max", "150000 100000", "100000 50000"),
                               ("memory.swap.max", "0", "max"), ("pids.max", "128", "64")]:
        (parent / name).write_text(outer)
        (leaf / name).write_text(inner)
    return proc, root, parent, leaf


def test_ancestor_limits_and_fractional_cpu(hierarchy):
    proc, _, _, _ = hierarchy
    result = runner_preflight.cgroup_limits(proc)
    assert result == {"hierarchy": "unified", "coverage": "visible_hierarchy", "limits": {
        "memory.max": {"status": "finite", "value": 4294967296},
        "cpu.max": {"status": "finite", "value": 1.5, "quota_ratio": [3, 2]},
        "memory.swap.max": {"status": "finite", "value": 0},
        "pids.max": {"status": "finite", "value": 64},
    }}


def test_hybrid_preserves_missing_controllers(hierarchy):
    proc, _, parent, leaf = hierarchy
    (proc / "self/cgroup").write_text("0::/service/job\n2:cpu:/service/job\n")
    (parent / "cpu.max").rename(parent / "cpu-v1")
    (leaf / "cpu.max").rename(leaf / "cpu-v1")
    (parent / "memory.max").write_text("max")
    (leaf / "memory.swap.max").write_text("bad limit")
    result = runner_preflight.cgroup_limits(proc)
    assert result["hierarchy"] == "hybrid"
    assert result["limits"]["cpu.max"] == {"status": "missing"}
    assert result["limits"]["memory.max"] == {"status": "unlimited", "value": "max"}
    assert result["limits"]["memory.swap.max"] == {"status": "invalid"}


@pytest.mark.parametrize("membership,expected", [("3:memory:/service/job\n", "legacy"),
                                                 ("0::/../../service/job\n", "unified"),
                                                 ("0::/nonexistent\n", "unified"),
                                                 ("0::/\n0::/service/job\n", "unified")])
def test_incompatible_membership_is_unavailable(hierarchy, membership, expected):
    proc, _, _, _ = hierarchy
    (proc / "self/cgroup").write_text(membership)
    snapshot = runner_preflight.cgroup_limits(proc)
    assert snapshot["hierarchy"] == expected
    assert snapshot["coverage"] == "unavailable"


def test_mount_subtree_and_unreadable_ancestor(hierarchy, monkeypatch):
    proc, _, parent, _ = hierarchy
    mount = parent.as_posix().replace(" ", r"\040")
    (proc / "self/mountinfo").write_text(f"20 1 0:1 /service {mount} rw - cgroup2 cgroup2 rw\n")
    original = Path.read_text

    def read(path, *args, **kwargs):
        if path == parent / "memory.max":
            raise PermissionError("SECRET")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read)
    result = runner_preflight.cgroup_limits(proc)
    assert result["coverage"] == "subtree_only"
    assert result["limits"]["memory.max"] == {"status": "unreadable"}
    assert result["limits"]["cpu.max"]["value"] == 1.5


def test_runner_lanes_watermarks_and_dependencies(hierarchy, monkeypatch):
    proc, root, _, _ = hierarchy
    volume = SimpleNamespace(f_blocks=110, f_bfree=20, f_bavail=10, f_frsize=1024,
                             f_files=100, f_ffree=90, f_favail=90)
    monkeypatch.setattr(os, "statvfs", lambda path: volume, raising=False)
    monkeypatch.setattr(runner_preflight.shutil, "which", lambda command, **_: None if command == "lean" else "x")
    options = dict(workspace=root, cache_dir=root, disk_max=90, inode_max=95,
                   network=False, hosts={"github": "github.com"}, timeout=1, env={}, proc=proc)
    result = runner_preflight.collect(lane="build", **options)
    assert result["blockers"] == ["workspace.bytes", "cache.bytes", "lean"]
    assert result["storage"]["workspace"]["bytes"]["available"] == 10240
    assert result["storage"]["workspace"]["inodes"]["status"] == "ok"
    assert result["host"] == {"wsl": True, "pid1_systemd": True,
                              "host_swap": {"total_bytes": 1048576, "free_bytes": 524288}}
    (proc / "self/cgroup").write_text("2:memory:/job\n")
    assert runner_preflight.collect(lane="lint", **dict(options, disk_max=95))["status"] == "checks_passed"
    incompatible = runner_preflight.collect(lane="build", **dict(options, disk_max=95))
    assert set(incompatible["blockers"]) == {"cgroup_coverage", *runner_preflight.LIMITS, "lean"}


def test_probe_distinguishes_direct_timeout_proxy_http_and_private_proxy(monkeypatch):
    calls = []

    def curl(args, timeout, env):
        calls.append(args)
        if "--get" in args:
            return {"status": "success"}, '{"Status":0,"Answer":[{"type":1,"data":"192.0.2.5"}]}'
        if "--proxy" in args:
            assert "http://127.0.0.1:4821" in args
            return {"status": "success"}, "403 200"
        return {"status": "timeout"}, "000 000"

    monkeypatch.setattr(preflight_network, "_curl", curl)
    credential = "SECRET"
    report = preflight_network.probe({"github": "github.test", "gitea": "gitea.test", "r2": None}, 1,
                                     {"HTTPS_PROXY": "http://" + f"user:{credential}@proxy.test:99",
                                      "QATLIB_CI_GITHUB_HTTPS_PROXY": "http://127.0.0.1:4821"})
    assert report["github"]["direct"]["status"] == "timeout"
    assert report["github"]["proxy"] == {"status": "reachable", "http_status": 403}
    assert report["gitea"]["proxy"]["status"] == "credentials_omitted"
    assert report["r2"]["status"] == "not_configured"
    assert "SECRET" not in str(calls) + str(report)
    assert "github.test:443:192.0.2.5" in calls[1]


def test_curl_uses_clean_config_and_captures_no_stderr(monkeypatch):
    def run(args, **options):
        assert args[:2] == ["curl", "-q"]
        assert options["env"] == {"PATH": "expected"}
        assert options["stderr"] == subprocess.DEVNULL
        return subprocess.CompletedProcess(args, 60, stdout=b"")

    monkeypatch.setattr(preflight_network.subprocess, "run", run)
    assert preflight_network._curl([], 1, {"PATH": "expected", "AWS_SECRET_ACCESS_KEY": "SECRET"})[0]["status"] == "tls_untrusted"


@pytest.mark.parametrize("value", ["https://example.test/SECRET", "example.test:123", "user:SECRET@host"])
def test_hostname_rejects_sensitive_url_without_echo(value):
    with pytest.raises(argparse.ArgumentTypeError) as error:
        preflight_network.hostname(value)
    assert "SECRET" not in str(error.value)


def test_proxy_auth_rejection_and_dns_failure(monkeypatch):
    monkeypatch.setattr(preflight_network, "_curl", lambda *args: ({"status": "curl_failed"}, "000 407"))
    assert preflight_network._head("example.test", [], 1, {})["status"] == "proxy_auth_required"
    monkeypatch.setattr(preflight_network, "_curl", lambda *args: ({"status": "success"}, '{"Status":3}'))
    assert preflight_network._resolve("example.test", 1, {}) == ({"status": "nxdomain"}, None)


def test_cli_has_separate_streams_and_failure_exit(monkeypatch, capsys):
    monkeypatch.setattr(runner_preflight, "cgroup_limits", lambda _: {
        "hierarchy": "legacy", "coverage": "unavailable",
        "limits": {name: {"status": "unavailable"} for name in runner_preflight.LIMITS}})
    assert runner_preflight.main(["--json"]) == 1
    output = capsys.readouterr()
    assert json.loads(output.out)["status"] == "blocked"
    assert "memory.max" in output.err


def test_runner_preflight_forwarding_preserves_legacy_report(monkeypatch, tmp_path, capsys):
    from qatlib.cli import main

    payload = {"schema_version": 1, "lane": "lint", "status": "checks_passed", "blockers": []}
    calls = []

    def collect(**options):
        calls.append({key: value for key, value in options.items() if key != "env"})
        return payload

    monkeypatch.setattr(runner_preflight, "collect", collect)
    monkeypatch.setattr(runner_preflight, "summary", lambda _: "checks passed")
    argv = ["--lane", "lint", "--workspace", str(tmp_path), "--cache-dir", str(tmp_path),
            "--disk-max-percent", "85", "--inode-max-percent", "70", "--network",
            "--github-host", "github.test", "--gitea-host", "gitea.test", "--r2-host", "r2.test",
            "--timeout", "2", "--json"]
    assert runner_preflight.main(argv) == 0
    legacy = capsys.readouterr()
    assert json.loads(legacy.out) == payload and legacy.err == "checks passed\n"
    assert main(["runner", "preflight", *argv]) == 0
    current = capsys.readouterr()
    report = json.loads(current.out)
    assert report["schema"] == 1 and report["command"] == "runner preflight" and report["data"] == payload
    assert report["diagnostics"] == [] and not current.err
    assert calls == [dict(lane="lint", workspace=tmp_path, cache_dir=tmp_path, disk_max=85, inode_max=70,
                          network=True, hosts={"github": "github.test", "gitea": "gitea.test", "r2": "r2.test"},
                          timeout=2)] * 2
