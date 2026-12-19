"""Test the public command and CI path without any remote write or compiler call."""
from contextlib import nullcontext
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from qatlib.cli import main
from qatlib.env import cache, ci, prepare, r2_cache, toolchain, workspace
from qatlib.project.config import load_config

CHECKS = '[validation]\naudit=["lake","exe","audit","{modules}"]\n'
HOOKS = '[ci]\nlint=[["example-cli","docs","--check"],["example-cli","contracts"]]\n'


@pytest.fixture
def project(tmp_path):
    (tmp_path / "lakefile.toml").write_text(
        'name="Example"\ndefaultTargets=["Example"]\n[[lean_lib]]\nname="Example"\n'
        '[[lean_exe]]\nname="audit"\n')
    (tmp_path / "lean-toolchain").write_text("leanprover/lean4:v4.35.0\n")
    (tmp_path / "lake-manifest.json").write_text('{"packages":[]}')
    (tmp_path / "qatlib-env.toml").write_text(CHECKS + HOOKS)
    return tmp_path


def test_new_workspace_file_cannot_silently_drop_existing_verification(project):
    (project / "qatlib.toml").write_text("schema=1\n")
    assert load_config(project).metadata["validation_audit"] == (("lake", "exe", "audit", "{modules}"),)


@pytest.mark.parametrize("bad", [
    '[validation]\naudit=[]', '[validation]\naudit=["lake","","audit"]',
    '[validation]\naudit=["lake","{modules}","{modules}"]',
    '[validation]\ntest="false"', '[ci]\nlint="echo bad"',
    '[ci]\nlegacy_metadata_adapter="adapter"\nlint=[]'])
def test_invalid_verification_is_rejected_before_build(project, bad):
    (project / "qatlib-env.toml").write_text(bad)
    with pytest.raises(ValueError):
        load_config(project)


@pytest.mark.parametrize("scoped", [True, False])
@pytest.mark.parametrize("fail", [True, False])
def test_installed_command_cannot_skip_a_declared_audit(project, monkeypatch, scoped, fail):
    from qatlib.env import check_scoped_env_lint
    calls = []

    def child(command, **kwargs):
        calls.append(command)
        if fail and command[:3] == ["lake", "exe", "audit"]:
            raise subprocess.CalledProcessError(1, command)

    monkeypatch.setattr(workspace, "run", child)
    monkeypatch.setattr(workspace, "admitted_gate", lambda *args: nullcontext())
    monkeypatch.setattr(workspace, "environment", lambda *args, **kwargs: {})
    monkeypatch.setattr(toolchain, "resolve_installed_toolchain",
                        lambda *_: SimpleNamespace(environment=lambda env: env))
    monkeypatch.setattr(check_scoped_env_lint, "main", lambda *args, **kwargs: 0)
    monkeypatch.setattr(prepare, "_locked_dependencies", lambda _: True)
    mode = ["--module", "Example.X"] if scoped else ["--full"]
    assert main(["check", "--no-prepare", "--allow-local-heavy", "-C", str(project), *mode]) == int(fail)
    assert calls[-1] == ["lake", "exe", "audit", *(["Example.X"] if scoped else [])]
    assert ["lake", "test"] not in calls


def test_declared_lint_steps_replace_legacy_discovery(project, monkeypatch):
    legacy = project / "python/unrelated/check_meta_v2.py"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("# fixture")
    monkeypatch.setattr(workspace, "package_name", lambda _: "Example")
    monkeypatch.setattr(workspace, "ensure_pkg_mirror", lambda *_: None)
    monkeypatch.setattr(r2_cache, "package_environment", lambda _, env, **kwargs: env)
    monkeypatch.setattr(ci, "source_import_gate", lambda _: None)
    monkeypatch.setattr(ci, "mirror_main", lambda *_: None)
    monkeypatch.setattr(ci.shutil, "which", lambda *args, **kwargs: None)
    calls = []
    monkeypatch.setattr(workspace, "run", lambda command, **kwargs: calls.append(command))
    ci.lint(project, {})
    assert calls == [["git", "diff", "--check"], ["example-cli", "docs", "--check"],
                     ["example-cli", "contracts"]]


@pytest.mark.parametrize("mode", ["missing", "audit_fails", "ok"])
def test_ci_audit_precedes_both_cache_mappings(project, monkeypatch, mode):
    if mode == "missing":
        (project / "qatlib-env.toml").write_text("")
    env = {"ELAN_TOOLCHAIN": "leanprover/lean4:v4.35.0", "TMPDIR": str(project),
           "LAKE_CACHE_DIR": str(project / "cache")}
    calls = []

    def child(command, **kwargs):
        calls.append(command)
        if mode == "audit_fails" and command == ["lake", "exe", "audit"]:
            raise RuntimeError("failed audit")

    monkeypatch.setattr(workspace, "run", child)
    monkeypatch.setattr(workspace, "git_head", lambda _: "a" * 40)
    monkeypatch.setattr(ci, "source_import_gate", lambda _: None)
    monkeypatch.setattr(ci, "input_tree", lambda *_: "b" * 40)
    monkeypatch.setattr(ci, "root_candidate", lambda *_: ("none", None))
    monkeypatch.setattr(cache, "cache_activity", lambda *_: nullcontext())
    monkeypatch.setattr(cache, "compile_once", lambda *_: project / "manifest")
    monkeypatch.setattr(ci, "may_publish", lambda *_: True)
    monkeypatch.setattr(ci, "cache_settings", lambda *_: {})
    monkeypatch.setattr(ci, "cache_service", lambda *args, **kw: {"revisionEndpoint":"https://example.invalid"})
    monkeypatch.setattr(ci, "write_key", lambda *_: None)
    monkeypatch.setattr(r2_cache, "native_key_environment", lambda *_: {})
    monkeypatch.setattr(ci, "delta_manifest", lambda *_: ("", 0))
    monkeypatch.setattr(ci, "authenticated", lambda *_: nullcontext({}))
    restore = Mock()
    monkeypatch.setattr(ci, "publish_and_verify_mapping", restore)
    with (pytest.raises(ValueError, match="refusing cache publication") if mode == "missing" else
          pytest.raises(RuntimeError, match="failed audit") if mode == "audit_fails" else nullcontext()):
        ci._build_prepared(project, env, "Example", "Example", ["Example"], "example/repo")
    assert calls == [["lake", "lint"]] + ([] if mode == "missing" else [["lake", "exe", "audit"]])
    if mode == "ok":
        assert restore.call_count == 2
        assert restore.call_args_list[0].args[3].endswith("/inputs/" + "b" * 40 + ".jsonl")
        assert restore.call_args_list[1].args[3].endswith("/" + "a" * 40 + ".jsonl")
    else:
        restore.assert_not_called()
