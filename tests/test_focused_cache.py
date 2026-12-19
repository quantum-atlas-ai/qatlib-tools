"""The native client and transport are replaced. Exercise the real CLI, locks and routing."""
import json
import os
from pathlib import Path
import subprocess
from unittest.mock import Mock

import pytest

from qatlib.cli import main
from qatlib.env import prepare, workspace
from qatlib.env.focused_cache import OFFICIAL
from tests._git_fixture import snapshot
from tests._toolchain_fixture import install_fixture, LOCK

MATH = "https://github.com/leanprover-community/mathlib4.git"


@pytest.fixture
def project(tmp_path, monkeypatch):
    for key in ("ELAN_TOOLCHAIN", "QATLIB_PROFILE", "QATLIB_SOURCE_ROOT", "QATLIB_REAL_SYSROOT", "QATLIB_REAL_LEAN"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("ELAN_HOME", str(tmp_path / "elan"))
    monkeypatch.setenv("QATLIB_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("LAKE_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("LAKE_CACHE_KEY", "private-root-secret")
    install_fixture(tmp_path / "elan")
    p = tmp_path / "project"
    deps = p / ".lake/packages"
    q = deps / "Qatlib"
    entries = []
    for name, url in [("Qatlib", OFFICIAL), ("mathlib", MATH)]:
        folder = deps / name
        folder.mkdir(parents=True)
        subprocess.run(["git", "init", "-q"], cwd=folder, check=True)
        (folder / "lakefile.toml").write_text(f'name="{name}"\n[[lean_lib]]\nname="{name}"\n')
        if folder == q:
            (q / "Qatlib").mkdir()
            (q / "Qatlib.lean").write_text("import Qatlib.A\n")
            (q / "Qatlib/A.lean").write_text("module\npublic import Qatlib.C\n/- import Qatlib.False -/\n")
            (q / "Qatlib/B.lean").write_text("import Qatlib.C\nimport Mathlib.Init\n")
            (q / "Qatlib/C.lean").write_text("import Mathlib.Init\n")
            (q / "lean-toolchain").write_text(LOCK + "\n")
            (q / "lake-manifest.json").write_text('{"packages": []}')
            (q / "lake-cache.toml").write_text(
                'cache.defaultService="test"\n[[cache.service]]\nname="test"\nkind="s3"\n'
                'revisionEndpoint="https://example.invalid/rev"\nartifactEndpoint="https://example.invalid/art"\n')
            snapshot(q)
            (q / "README.md").write_text("another revision")
        entries.append(dict(name=name, url=url, type="git", rev=snapshot(folder)))
    (p / "lakefile.toml").write_text('name="Example"\n[[lean_lib]]\nname="Example"\n[[lean_exe]]\nname="cache"\n')
    (p / "lean-toolchain").write_text(LOCK + "\n")
    (p / "lake-manifest.json").write_text(json.dumps({"packages": entries}))
    monkeypatch.setattr(prepare, "prepare", Mock(side_effect=AssertionError("general prepare")))
    monkeypatch.setattr(prepare, "_restore_artifacts", Mock(side_effect=AssertionError("eager fetch")))
    monkeypatch.setattr(workspace, "resolve_dependencies", Mock(side_effect=AssertionError("unexpected resolution")))
    return p


@pytest.fixture
def trace(project, monkeypatch):
    requests, commands = [], []

    def fetch(url, destination, cwd, env, name):
        assert name == "Qatlib" and cwd == project
        assert "LAKE_CACHE_KEY" not in env
        assert url.startswith("https://example.invalid/rev/quantum-atlas-ai/qatlib/tc/")
        requests.append(url)
        destination.write_text('"2026-03-17"\n["123456789abcdef0","abcdef1234567890.ltar"]\n')
        return "200"

    def managed(cmd, *, cwd, env, building, capture_output):
        assert cwd == project and capture_output
        assert "LAKE_CACHE_KEY" not in env
        commands.append(cmd)
        if cmd[:3] == ["lake", "cache", "add"]:
            assert "--package=Qatlib" in cmd and "--repo=quantum-atlas-ai/qatlib" in cmd
            folder = Path(env["LAKE_CACHE_DIR"]) / "outputs/Qatlib"
            folder.mkdir(parents=True)
            (folder / "123456789abcdef0.json").write_text(json.dumps(
                {"schemaVersion": "2026-02-25", "data": "abcdef1234567890.ltar"}))
        else:
            assert building
            if cmd[:3] == ["lake", "--no-build", "build"]:
                assert env["LAKE_RESTORE_ARTIFACTS"] == "true"
                folder = project / ".lake/packages/Qatlib/.lake/build/lib/lean/Qatlib"
                folder.mkdir(parents=True, exist_ok=True)
                for name in "ABC":
                    for ext in (".olean", ".trace", ".olean.server"):
                        (folder / (name + ext)).write_bytes(b"test output")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(prepare, "_fetch", fetch)
    monkeypatch.setattr(workspace, "_managed_child", managed)
    return requests, commands


def call(project, capsys, *modules):
    rc = main(["cache", "get-qatlib", *modules, "-C", str(project), "--json"])
    doc = json.loads(capsys.readouterr().out)
    assert doc["exit_code"] == rc
    assert "private-root-secret" not in json.dumps(doc)
    return rc, doc


def test_restore_only_requested_closure(project, capsys, trace):
    lock = project / "lake-manifest.json"
    before = lock.read_bytes()
    result, data = call(project, capsys, "Qatlib.A", "Qatlib.B", "Qatlib.A")
    assert result == 0, data
    requests, commands = trace
    assert data["modules"] == ["Qatlib.A", "Qatlib.B"] and data["qatlib_modules"] == 3
    assert data["mathlib_roots"] == ["Mathlib.Init"]
    assert len(requests) == 1 and requests[0].endswith(data["revision"] + ".jsonl")
    assert len(commands) == 2 and commands[-1] == ["lake", "--no-build", "build", "Qatlib/+Qatlib.A", "Qatlib/+Qatlib.B"]
    assert lock.read_bytes() == before
    assert not list((project / ".lake").glob("qatlas-*.json*"))
    assert not (Path(os.environ["LAKE_CACHE_DIR"]) / "qatlib-verified-revisions").exists()


def test_bootstrap_is_explicit_and_qualified(project, capsys, trace):
    result, data = call(project, capsys, "--with-mathlib", "Qatlib.A")
    assert result == 0, data
    assert trace[1][0] == ["lake", "exe", "mathlib/cache", "get", "Mathlib.Init"]
    assert len(trace[1]) == 3 and trace[1][-1][-1] == "Qatlib/+Qatlib.A"


@pytest.mark.parametrize("name", ["Qatlib", "Mathlib.Init", "Qatlib..A", "Qatlib.A:olean", "Qatlib.A/B", "Qatlib."])
def test_bad_selection_is_a_usage_error(project, capsys, trace, name):
    assert call(project, capsys, name)[0] == 2
    assert trace == ([], [])


@pytest.mark.parametrize("bad", ["override", "url", "dirty", "missing", "disabled", "unpinned", "subdir"])
def test_reject_unusable_inputs_before_transport(project, capsys, trace, bad):
    file = project / "lake-manifest.json"
    lock = json.loads(file.read_bytes())
    if bad == "override":
        (project / ".lake/package-overrides.json").write_text("{}")
    elif bad == "dirty":
        (project / ".lake/packages/Qatlib/Qatlib/C.lean").write_text("import Qatlib.New")
    elif bad == "disabled":
        (project / "qatlib.toml").write_text("[packages.Qatlib]\nenabled=false\n")
    elif bad != "missing":
        field, value = {"url": ("url", OFFICIAL + "-fork"), "unpinned": ("rev", "main"),
                        "subdir": ("subDir", "copied")}[bad]
        lock["packages"][0][field] = value
        file.write_text(json.dumps(lock))
    result, _ = call(project, capsys, "Qatlib.Missing" if bad == "missing" else "Qatlib.A")
    assert result != 0 and trace == ([], [])


def test_only_exact_revision_and_matching_input_tree(project, capsys, trace, monkeypatch):
    attempts = []

    def miss(url, *args):
        attempts.append(url)
        return "404"

    monkeypatch.setattr(prepare, "_fetch", miss)
    code, data = call(project, capsys, "Qatlib.A")
    assert code == 69, data
    assert len(attempts) == 2 and "/inputs/" in attempts[1] and not trace[1]


def test_invalid_manifest_never_registers(project, capsys, trace, monkeypatch):
    def fetch(url, destination, *args):
        destination.write_text('"2026-03-17"\n')
        return "200"

    monkeypatch.setattr(prepare, "_fetch", fetch)
    assert call(project, capsys, "Qatlib.A")[0] == 69
    assert not trace[1]


def test_no_source_fallback_on_incomplete_restore(project, capsys, trace, monkeypatch):
    default = workspace._managed_child

    def fail(cmd, **kwargs):
        default(cmd, **kwargs)
        if "--no-build" in cmd:
            return subprocess.CompletedProcess(cmd, 3, "", "cache miss")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(workspace, "_managed_child", fail)
    assert call(project, capsys, "Qatlib.A")[0] == 69
    assert len(trace[1]) == 2 and "--no-build" in trace[1][-1]
    assert not list((project / ".lake").glob("qatlas-*.json*"))


def test_repeat_checks_with_lake_before_certifying_a_local_hit(project, capsys, trace):
    assert call(project, capsys, "Qatlib.A")[0] == 0
    trace[0].clear()
    trace[1].clear()
    rc, data = call(project, capsys, "--with-mathlib", "Qatlib.A")
    assert rc == 0 and data["mapping"] == "verified-local"
    assert trace[0] == []
    assert trace[1] == [["lake", "--no-build", "--no-cache", "build", "Qatlib/+Qatlib.A"]]


def test_missing_companion_refetches_only_selected_modules(project, capsys, trace):
    assert call(project, capsys, "Qatlib.A")[0] == 0
    q = project / ".lake/packages/Qatlib/.lake/build/lib/lean/Qatlib"
    (q / "C.trace").unlink()
    trace[1].clear()
    rc, data = call(project, capsys, "Qatlib.A")
    assert rc == 0 and data["mapping"].endswith(".jsonl")
    assert trace[1][0][:3] == ["lake", "cache", "add"]
    assert trace[1][1] == ["lake", "--no-build", "build", "Qatlib/+Qatlib.A"]


@pytest.mark.parametrize("exit_code", [1, 3])
def test_local_miss_and_unexpected_error_are_distinct(project, capsys, trace, monkeypatch, exit_code):
    assert call(project, capsys, "Qatlib.A")[0] == 0
    default = workspace._managed_child

    def stale(cmd, **kwargs):
        done = default(cmd, **kwargs)
        return subprocess.CompletedProcess(cmd, exit_code, "", "stale") if "--no-cache" in cmd else done

    trace[1].clear()
    monkeypatch.setattr(workspace, "_managed_child", stale)
    rc, data = call(project, capsys, "Qatlib.A")
    if exit_code == 3:
        assert rc == 0 and data["mapping"].endswith(".jsonl") and len(trace[1]) == 3
    else:
        assert rc == 69 and len(trace[1]) == 1


def test_lock_cannot_change_under_an_active_restore(project, capsys, trace, monkeypatch):
    default = workspace._managed_child

    def change(cmd, **kwargs):
        done = default(cmd, **kwargs)
        if "--no-build" in cmd:
            with (project / "lake-manifest.json").open("ab") as f:
                f.write(b" ")
        return done

    monkeypatch.setattr(workspace, "_managed_child", change)
    code, data = call(project, capsys, "Qatlib.A")
    assert code == 69 and "lock or checkout changed" in data["detail"]


def test_zero_exit_without_a_complete_module_is_not_enough(project, capsys, trace, monkeypatch):
    default = workspace._managed_child

    def missing(cmd, **kwargs):
        done = default(cmd, **kwargs)
        if "--no-build" in cmd:
            (project / ".lake/packages/Qatlib/.lake/build/lib/lean/Qatlib/A.olean.server").unlink()
        return done

    monkeypatch.setattr(workspace, "_managed_child", missing)
    code, data = call(project, capsys, "Qatlib.A")
    assert code == 69 and "did not materialize" in data["detail"]
