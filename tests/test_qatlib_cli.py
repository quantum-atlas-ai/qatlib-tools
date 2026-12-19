import json
from contextlib import nullcontext
from importlib.metadata import version
import os
from pathlib import Path
import shutil
import subprocess
import sys
from unittest.mock import Mock

import pytest

from qatlib.cli import main
from qatlib.env import budget, doctor, prepare, resources, toolchain, workspace
from tests._git_fixture import snapshot
from tests._toolchain_fixture import LOCK, install_fixture


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    (root / "lakefile.toml").write_text('name="Example"\n[[lean_lib]]\nname="Example"\n')
    (root / "lean-toolchain").write_text(LOCK + "\n")
    (root / "lake-manifest.json").write_text('{"packages": []}')
    (root / "Example.lean").write_text("def answer : Nat := 42\n")
    for name in ("ELAN_TOOLCHAIN", "QATLIB_REAL_SYSROOT", "QATLIB_REAL_LEAN", "QATLIB_PROFILE",
                 "QATLIB_SOURCE_ROOT", "QATLIB_RUNNER_CONFIG", "LAKE_PKG_URL_MAP"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ELAN_HOME", str(tmp_path / "elan"))
    monkeypatch.setenv("QATLIB_HOME", str(tmp_path / "user"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("LAKE_CACHE_DIR", str(tmp_path / "cache"))
    return root


def test_top_level_help_and_only_current_commands(capsys):
    assert main([]) == 0
    help_text = capsys.readouterr().out
    for command in ("init", "runner", "prepare", "build", "check", "run", "doctor", "retrieve",
                    "pr", "cache", "docs", "skills"):
        assert command in help_text
    for code in ("0", "1", "2", "69", "75", "78", "124"):
        assert f"  {code} " in help_text
    for command in ("env", "exec", "forge", "version"):
        with pytest.raises(SystemExit) as error:
            main([command])
        assert error.value.code == 2
    assert main(["-V"]) == 0
    assert capsys.readouterr().out.strip() == f"qatlib {version('qatlib')}"


@pytest.mark.parametrize("args", [
    ["prepare"], ["build", "Example"], ["build", "Example", "--no-prepare"],
    ["check", "Example.lean", "--no-prepare"], ["doctor"],
    ["cache", "get-mathlib", "Mathlib.Init"],
])
def test_missing_toolchain_never_executes_proxy_or_touches_network(project, monkeypatch, capsys, args):
    proxies = Path(os.environ["ELAN_HOME"]) / "bin"
    proxies.mkdir(parents=True)
    suffix = ".exe" if os.name == "nt" else ""
    for name in ("lean", "lake", "elan"):
        shutil.copyfile(sys.executable, proxies / (name + suffix))
    monkeypatch.setenv("PATH", str(proxies) + os.pathsep + os.environ.get("PATH", ""))
    prohibited = Mock(side_effect=AssertionError("attempted a managed child or mirror refresh"))
    monkeypatch.setattr(workspace, "_managed_child", prohibited)
    monkeypatch.setattr(workspace, "ensure_pkg_mirror", prohibited)
    monkeypatch.setattr(toolchain, "_verify", prohibited)
    assert main([*args, "--project", str(project), "--json"]) == 78
    out = capsys.readouterr()
    structured = json.loads(out.err.split("QATLIB_RESULT ", 1)[1])
    assert structured["category"] == "toolchain_missing" and not structured["retryable"]
    assert LOCK in structured["detail"]
    assert json.loads(out.out)["exit_code"] == 78
    assert not (project / ".lake").exists()
    prohibited.assert_not_called()


@pytest.fixture
def mathlib_checkout(project):
    root = project / ".lake/packages/mathlib"
    root.mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    (root / "lakefile.lean").write_text("-- mathlib fixture\n")
    revision = snapshot(root)
    lock = project / "lake-manifest.json"
    lock.write_text(json.dumps({"packages": [{"type": "git", "name": "mathlib", "rev": revision,
                                              "url": "https://github.com/leanprover-community/mathlib4.git"}]}))
    return root, revision, lock


@pytest.mark.parametrize("restore_olean", [True, False])
def test_scoped_mathlib_cli_only_runs_pinned_cache_client(project, mathlib_checkout, monkeypatch, capsys, restore_olean):
    install_fixture(Path(os.environ["ELAN_HOME"]))
    root, revision, lock = mathlib_checkout
    original_lock = lock.read_bytes()
    monkeypatch.setenv("QATLIB_GITHUB_PREFIX", "https://inherited.example/")
    monkeypatch.setenv("LAKE_CACHE_KEY", "sensitive-write-key")
    prohibited = Mock(side_effect=AssertionError("unexpected general prepare, build admission, or network resolution"))
    monkeypatch.setattr(prepare, "prepare", prohibited)
    monkeypatch.setattr(workspace, "_admit", prohibited)
    monkeypatch.setattr(workspace, "resolve_dependencies", prohibited)
    # The explicit package qualifier must select Mathlib even with a root cache target.
    with (project / "lakefile.toml").open("a") as config:
        config.write('[[lean_exe]]\nname="cache"\n')

    def managed(command, *, cwd, env, building, capture_output):
        assert command == ["lake", "exe", "mathlib/cache", "get", "Mathlib.Init"]
        assert cwd == project
        assert building and capture_output
        assert env["QATLIB_GITHUB_PREFIX"] == ""
        assert "LAKE_CACHE_KEY" not in env
        if restore_olean:
            olean = root / ".lake/build/lib/lean/Mathlib/Init.olean"
            olean.parent.mkdir(parents=True)
            olean.write_bytes(b"olean fixture")
        return subprocess.CompletedProcess(command, 0, "", "")

    child = Mock(side_effect=managed)
    monkeypatch.setattr(workspace, "_managed_child", child)
    code = main(["cache", "get-mathlib", "Mathlib.Init", "--no-gh-proxy", "--project", str(project), "--json"])
    result = json.loads(capsys.readouterr().out)
    if restore_olean:
        assert code == 0 and result["revision"] == revision and result["module"] == "Mathlib.Init"
    else:
        assert code == 69 and "did not restore Mathlib.Init" in result["detail"]
    assert lock.read_bytes() == original_lock
    child.assert_called_once()


@pytest.mark.parametrize("rejection", ["module", "extra_module", "fork", "git_override", "dirty"])
def test_scoped_mathlib_cli_rejects_unscoped_or_unverified_inputs(project, mathlib_checkout, monkeypatch, capsys, rejection):
    install_fixture(Path(os.environ["ELAN_HOME"]))
    root, _, lock = mathlib_checkout
    operands = ["Mathlib.Init"]
    if rejection == "module":
        operands = ["Mathlib"]
    elif rejection == "extra_module":
        operands += ["Mathlib.Data.Nat.Basic"]
    elif rejection == "fork":
        lock.write_text(lock.read_text().replace("leanprover-community", "example-fork"))
    elif rejection == "dirty":
        (root / "lakefile.lean").write_text("-- changed\n")
    else:
        (project / ".lake/package-overrides.json").write_text("{}")
    child = Mock(side_effect=AssertionError("unexpected cache child"))
    monkeypatch.setattr(workspace, "_managed_child", child)
    argv = ["cache", "get-mathlib", *operands, "--project", str(project), "--json"]
    assert main(argv) == (2 if rejection in {"module", "extra_module"} else 69)
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "error"
    assert result["category"] == ("usage" if result["exit_code"] == 2 else "cache_admission")
    child.assert_not_called()


def test_scoped_mathlib_forwards_structured_mirror_fetch_failure(project, mathlib_checkout, monkeypatch, capsys):
    from qatlib.env.github_transport import MirrorFetchError

    install_fixture(Path(os.environ["ELAN_HOME"]))
    _, revision, _ = mathlib_checkout
    url = "https://github.com/leanprover-community/mathlib4.git"
    monkeypatch.setattr(prepare, "_locked_dependencies", Mock(return_value=False))
    error = MirrorFetchError("mathlib", url, revision, "mirror.example", "timeout")
    resolve = Mock(side_effect=error)
    monkeypatch.setattr(workspace, "resolve_dependencies", resolve)
    assert main(["cache", "get-mathlib", "Mathlib.Init", "--gh-proxy", "https://mirror.example/",
                 "--project", str(project), "--json"]) == 69
    assert resolve.call_args.args[1]["QATLIB_GITHUB_PREFIX"] == "https://mirror.example/"
    output = capsys.readouterr()
    record = next(line for line in output.err.splitlines() if line.startswith("QATLIB_RESULT "))
    report = json.loads(output.out)
    assert report["schema"] == 1 and report["command"] == "cache get-mathlib"
    for result in (json.loads(record.removeprefix("QATLIB_RESULT ")), report, report["data"]):
        assert (result["dependency"], result["url"], result["locked_sha_short"]) == ("mathlib", url, revision[:12])
        assert result["http_status"] is None and result["retryable"] is False


def test_doctor_missing_toolchain_skips_planning_and_artifact_scans(project, monkeypatch, capsys):
    prohibited = Mock(side_effect=AssertionError("unexpected source or artifact scan"))
    monkeypatch.setattr(budget, "estimate", prohibited)
    monkeypatch.setattr(doctor, "_inspect_build", prohibited)
    monkeypatch.setattr(doctor, "_inspect_cache", prohibited)
    assert main(["doctor", "--project", str(project), "--json"]) == 78
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "error"
    assert result["category"] == "toolchain_missing"
    assert result["exit_code"] == 78
    assert result["retryable"] is False
    assert result["toolchain"]["locked"] == LOCK
    assert "plan" not in result
    prohibited.assert_not_called()


def test_resolver_honors_windows_names_and_rejects_hardlinked_shim(project, monkeypatch):
    import types
    home = Path(os.environ["ELAN_HOME"])
    root = install_fixture(home, ".exe")
    monkeypatch.setattr(toolchain, "sys", types.SimpleNamespace(platform="win32"))
    resolved = toolchain.resolve_installed_toolchain(project, os.environ)
    assert resolved.lean == root / "bin/lean.exe"
    assert resolved.lake == root / "bin/lake.exe"
    proxies = home / "bin"
    proxies.mkdir()
    os.link(resolved.lean, proxies / "elan.exe")
    with pytest.raises(toolchain.ToolchainMissing, match="missing or incomplete"):
        toolchain.resolve_installed_toolchain(project, os.environ)


def test_file_check_preserves_lean_options_and_revalidates_receipt(project, monkeypatch, capsys):
    install_fixture(Path(os.environ["ELAN_HOME"]))
    mock = Mock()
    monkeypatch.setattr(workspace, "run", mock)
    monkeypatch.setattr(prepare, "prepare", Mock(side_effect=AssertionError("unexpected prepare")))
    assert main(["check", "Example.lean", "--project", str(project), "--json",
                 "--no-prepare", "--", "-DmaxRecDepth=2000"]) == 0
    assert mock.call_args.args[0] == ["lake", "--no-build", "lean", str(project / "Example.lean"),
                                     "--", "-DmaxRecDepth=2000"]
    assert json.loads(capsys.readouterr().out)["prepare_receipt"]["status"] == "absent"


def test_check_validates_paths_before_resolving_or_preparing(project, monkeypatch, capsys):
    for module, name in ((toolchain, "resolve_installed_toolchain"), (prepare, "prepare")):
        monkeypatch.setattr(module, name, Mock(side_effect=AssertionError("unexpected setup")))
    outside = project.parent / "Outside.lean"
    outside.write_text("def outside := 0\n")
    for file in (project / "missing.lean", outside, project / "lakefile.toml"):
        assert main(["check", "-C", str(project), str(file), "--json"]) == 2
        assert json.loads(capsys.readouterr().out)["category"] == "usage"
    assert not (project / ".lake").exists()


def test_json_usage_errors_disable_abbreviations_and_ignore_lean_literals(capsys):
    assert main(["prepare", "--proj", ".", "--json"]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["exit_code"] == 2 and result["diagnostics"][0]["category"] == "usage"
    with pytest.raises(SystemExit) as error:
        main(["check", "--lint", "--", "--json"])
    assert error.value.code == 2 and capsys.readouterr().out == ""


def test_full_check_requires_authorization_before_preparing(project, monkeypatch, capsys):
    install_fixture(Path(os.environ["ELAN_HOME"]))
    setup = Mock()
    monkeypatch.setattr(prepare, "prepare", setup)
    assert main(["check", "--full", "--project", str(project), "--json"]) == 1
    setup.assert_not_called()
    report = json.loads(capsys.readouterr().out)
    assert report["stages"] == {"build": "skipped", "lint": "skipped", "test": "skipped"}


def test_full_check_reports_executed_and_skipped_stages(project, monkeypatch, capsys):
    install_fixture(Path(os.environ["ELAN_HOME"]))
    monkeypatch.setattr(workspace, "admitted_gate", Mock(return_value=nullcontext()))
    run = Mock(side_effect=[None, subprocess.CalledProcessError(1, ["lake", "lint"])])
    monkeypatch.setattr(workspace, "run", run)
    assert main(["check", "--full", "--allow-local-heavy", "--no-prepare",
                 "--project", str(project), "--json"]) == 1
    assert [row.args[0] for row in run.call_args_list] == [["lake", "build"], ["lake", "lint"]]
    assert json.loads(capsys.readouterr().out)["stages"] == {
        "build": "passed", "lint": "failed", "test": "skipped"}


def test_pr_checks_uses_exact_repository_and_head(monkeypatch, capsys):
    from qatlib_forge import pr_evidence, repo_api
    checks = Mock(return_value={"head_sha": "a" * 40, "checks": []})
    monkeypatch.setattr(pr_evidence, "checks", checks)
    monkeypatch.setattr(repo_api, "auth_token", lambda _repo: "")
    assert main(["pr", "checks", "https://github.com/example/lib/pull/5",
                 "--expect-head", "a" * 40, "--json"]) == 0
    api, number = checks.call_args.args
    assert number == 5 and api.ref.slug == "example/lib"
    assert checks.call_args.kwargs["expected_head"] == "a" * 40
    assert json.loads(capsys.readouterr().out)["head_sha"] == "a" * 40
    assert main(["pr", "merge", "5", "--repo", "example/lib", "--expect-head", "short", "--json"]) == 1
    assert "SHA" in json.loads(capsys.readouterr().out)["detail"]


def test_publish_refuses_untrusted_event_or_stale_head_before_credentials(project, monkeypatch, capsys):
    key_lookup = Mock(side_effect=AssertionError("accessed write credentials"))
    from qatlib_env import r2_cache
    monkeypatch.setattr(r2_cache, "credential_variables", key_lookup)
    args = ["cache", "publish", "--project", str(project), "--expect-head", "a" * 40, "--json"]
    for event, commit in (("pull_request", "a" * 40), ("push", "b" * 40)):
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        monkeypatch.setenv("GITHUB_EVENT_NAME", event)
        monkeypatch.setenv("GITHUB_SHA", commit)
        monkeypatch.setenv("GITHUB_REF", "refs/heads/main")
        monkeypatch.setenv("GITHUB_REF_PROTECTED", "true")
        assert main(args) == 1
        assert "protected CI branch run" in json.loads(capsys.readouterr().out)["detail"]
    key_lookup.assert_not_called()


def test_hook_uses_cwd_and_project_policy_and_reports_stale_receipt(project, monkeypatch, capsys):
    install_fixture(Path(os.environ["ELAN_HOME"]))
    monkeypatch.chdir(project)
    monkeypatch.setenv("ORCA_WORKTREE_PATH", str(project.parent / "other"))
    monkeypatch.setenv("ORCA_ROOT_PATH", str(project.parent / "other-source"))
    (project / "qatlib.toml").write_text("schema = 1\n[prepare.hook]\noffline = true\n")
    monkeypatch.setenv("LAKE_CACHE_DIR", "")
    monkeypatch.setenv("LAKE_EXAMPLE_CACHE_KEY", "fixture-reader:never-write-this")
    host = resources.HostResources(24 * resources.GIB, 18 * resources.GIB, 8, 8, 18 * resources.GIB)
    monkeypatch.setattr(resources, "probe_resources", lambda: host)
    assert main(["prepare", "--hook", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "deferred"
    assert result["data"]["offline"] is True
    assert result["ready_for"] == {"locked_dependencies": True, "warm_cache": False}
    path = project / ".lake/qatlib/prepare-receipt.json"
    assert "never-write-this" not in path.read_text(encoding="utf-8")
    host = resources.HostResources(24 * resources.GIB, 4 * resources.GIB, 8, 8, 4 * resources.GIB)
    assert main(["doctor", "--project", str(project), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["prepare_receipt"]["status"] == "current"
    assert report["cache"]["state"] == "disabled"
    with monkeypatch.context() as changed:
        changed.setenv("QATLIB_JOBS", "3")
        assert main(["doctor", "--project", str(project), "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["prepare_receipt"]["status"] == "stale"
    (project / "lake-manifest.json").write_text('{"packages": []}\n')
    assert main(["doctor", "--project", str(project), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["prepare_receipt"]["status"] == "stale"
def test_runner_help_hides_private_cli_inputs(capsys):
    for action in ("doctor", "maintain", "render", "preflight"):
        with pytest.raises(SystemExit) as error:
            main(["runner", action, "--help"])
        assert error.value.code == 0
        assert f"qatlib runner {action}" in capsys.readouterr().out
    private = "https://" + "private-user:private-token@example.invalid"
    assert main(["runner", private, "--json"]) == 2
    output = capsys.readouterr()
    assert private not in output.out + output.err
    assert json.loads(output.out)["command"] == "runner"
