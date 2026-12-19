import json
from pathlib import Path
import subprocess

import pytest

from qatlib.cli import main
from qatlib.env import prepare, toolchain, workspace
from qatlib.project.config import load_config
from qatlib.project.git import linked_primary, source_scope
from tests._git_fixture import snapshot
from tests._toolchain_fixture import LOCK, install_fixture


def git(*args, cwd):
    return subprocess.check_output(["git", *map(str, args)], cwd=cwd).strip().decode()


def lean_project(path):
    path.mkdir(parents=True, exist_ok=True)
    (path / "lakefile.toml").write_text('name = "Example"\n')
    (path / "lean-toolchain").write_text(LOCK + "\n")
    (path / "lake-manifest.json").write_text('{"packages": []}')


def test_linked_worktree_maps_the_project_subdirectory(tmp_path, monkeypatch):
    primary = tmp_path / "primary source"
    lean_project(primary / "lean")
    git("init", "-q", cwd=primary)
    snapshot(primary)
    linked = tmp_path / "linked tree"
    git("worktree", "add", "-q", "--detach", linked, cwd=primary)
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "wrong.git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(tmp_path))
    monkeypatch.setenv("GIT_COMMON_DIR", str(tmp_path / "wrong-common"))
    assert linked_primary(linked / "lean") == primary / "lean"
    assert linked_primary(primary / "lean") is None


@pytest.mark.parametrize("layout", ["bare", "separate", "subtree-only"])
def test_unsupported_worktree_layout_does_not_guess_sources(tmp_path, layout):
    primary = tmp_path / "primary"
    lean_project(primary)
    linked = tmp_path / "linked"
    if layout == "separate":
        store = tmp_path / "storage" / ".git"
        store.parent.mkdir()
        git("init", "-q", "--separate-git-dir", store, cwd=primary)
    else:
        git("init", "-q", cwd=primary)
    snapshot(primary)
    if layout == "subtree-only":
        lean_project(linked)
        (linked / ".git").write_text(f"gitdir: {tmp_path / 'unmounted/.git/worktrees/linked'}\n")
    elif layout == "bare":
        storage = tmp_path / "bare.git"
        git("clone", "-q", "--bare", primary, storage, cwd=tmp_path)
        git("worktree", "add", "-q", "--detach", linked, cwd=storage)
    else:
        git("worktree", "add", "-q", "--detach", linked, cwd=primary)
    assert linked_primary(linked) is None
    assert workspace.candidate_sources(linked, None, {"QATLIB_PKG_MIRROR": ""}) == []


def test_package_mirror_uses_the_supplied_home_in_a_minimal_environment(tmp_path, monkeypatch):
    project = tmp_path / "project"
    lean_project(project)
    mirror = tmp_path / "pkg-mirror"
    mirror.mkdir()

    def unavailable():
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(Path, "home", unavailable)
    env = {"HOME": str(tmp_path)}
    assert workspace.candidate_sources(project, None, env) == [mirror]
    assert workspace.network_environment(project, env)["QATLIB_PKG_MIRROR"] == str(mirror)
    assert workspace.candidate_sources(project, None, {}) == []
    assert workspace.network_environment(project, {}) == {}


@pytest.fixture
def source_project(tmp_path, monkeypatch):
    project, source, wrong = (tmp_path / directory for directory in ("consumer", "source repo", "same pin"))
    lean_project(project)
    source.mkdir()
    git("init", "-q", cwd=source)
    (source / "export.toml").write_text('schema = 1\n[profiles.edit]\ncache_mode = "plan"\n')
    pin = snapshot(source)
    url = "https://git.example.test:8443/Owner/Dependency"
    git("remote", "add", "origin", url, cwd=source)
    git("clone", "-q", source, wrong, cwd=tmp_path)
    git("remote", "set-url", "origin", url.replace("/Owner/", "/owner/"), cwd=wrong)
    (project / "lake-manifest.json").write_text(json.dumps({"packages": [
        {"name": "Dependency", "type": "git", "rev": pin, "url": url}
    ]}))
    (project / "qatlib.toml").write_text(
        'schema = 1\nextends = ["repo:Dependency#export.toml"]\n'
        '[defaults]\nprofile = "local"\n[prepare.hook]\nprofile = "edit"\noffline = true\n'
        '[profiles.local]\ncache_mode = "plan"\n')
    monkeypatch.delenv("QATLIB_PROFILE", raising=False)
    monkeypatch.setenv("QATLIB_PKG_MIRROR", "")
    monkeypatch.setenv("QATLIB_SOURCE_ROOT", str(wrong))
    monkeypatch.setenv("QATLIB_HOME", str(tmp_path / "tool-home"))
    monkeypatch.setenv("ELAN_HOME", str(tmp_path / "elan"))
    monkeypatch.setenv("LAKE_CACHE_DIR", "")
    monkeypatch.chdir(tmp_path)
    return project, source, wrong


def test_explicit_source_and_project_are_selected_before_inheritance(source_project, monkeypatch, capsys):
    project, source, _ = source_project
    install_fixture(project.parent / "elan")
    monkeypatch.setenv("ORCA_WORKTREE_PATH", str(source))
    monkeypatch.setenv("ORCA_ROOT_PATH", str(source))
    argv = ["prepare", "-C", project.name, "--hook", "--json"]
    assert main(argv) == 69
    assert "regular configuration export.toml unavailable" in json.loads(capsys.readouterr().out)["detail"]
    assert not (project / ".lake").exists()
    assert main([*argv, "--from", f"../{source.name}"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "deferred" and result["offline"] is True
    receipt = json.loads(Path(result["receipt"]).read_text(encoding="utf-8"))
    assert receipt["profile"] == "edit" and receipt["project"] == str(project)
    assert not (source / ".lake").exists()


def test_online_local_objects_require_the_locked_repository_and_never_scan_siblings(source_project):
    project, source, wrong = source_project
    (project / "qatlib.toml").write_text("schema = 1\n")
    env = {"QATLIB_PKG_MIRROR": "", "QATLIB_SOURCE_ROOT": str(source)}
    assert workspace.dependency_url_map(project, source=wrong, env=env) == {}
    assert workspace.dependency_url_map(project, env={**env, "QATLIB_SOURCE_ROOT": ""}) == {}
    assert workspace.dependency_url_map(project, env=env) == {"Dependency": str(source)}
    git("config", "--add", "remote.origin.url", "https://git.example.test/other", cwd=source)
    assert workspace.dependency_url_map(project, env=env) == {}


def test_root_and_hook_profiles_have_distinct_precedence(source_project):
    project, source, _ = source_project
    env = {"QATLIB_PKG_MIRROR": ""}
    with source_scope(project, env, source):
        assert load_config(project, env).profile_name == "local"
        hook_env, offline = prepare.hook_policy(project, env, False)
        assert load_config(project, hook_env).profile_name == "edit" and offline
        hook_env, _ = prepare.hook_policy(project, {**env, "QATLIB_PROFILE": "local"}, False)
        assert load_config(project, hook_env).profile_name == "local"


@pytest.mark.parametrize("control", ['[defaults]\nprofile = "edit"', '[prepare.hook]\noffline = false'])
def test_root_prepare_fields_cannot_be_inherited(source_project, control):
    project, source, _ = source_project
    exported = source / "export.toml"
    exported.write_text(exported.read_text() + control + "\n")
    lock = workspace.manifest(project)
    lock["packages"][0]["rev"] = snapshot(source)
    (project / "lake-manifest.json").write_text(json.dumps(lock))
    with pytest.raises(ValueError, match="unsupported qatlib schema or configuration field"):
        load_config(project, {"QATLIB_SOURCE_ROOT": str(source)})


def test_install_conflicts_with_explicit_or_configured_offline_without_writes(source_project, capsys, monkeypatch):
    project, _, _ = source_project
    monkeypatch.setattr(toolchain, "install", lambda *_a, **_kw: pytest.fail("unexpected toolchain installation"))
    before = {path: path.read_bytes() for path in project.iterdir()}
    for mode in ("--offline", "--hook"):
        assert main(["prepare", mode, "--install-toolchain", "--project", str(project), "--json"]) == 2
        report = json.loads(capsys.readouterr().out)
        assert report["category"] == "usage"
        assert {path: path.read_bytes() for path in project.iterdir()} == before
