import json
import os
from pathlib import Path
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

import pytest

from qatlib.cli import main as qatlib_main
from qatlib_env import admission, offline, prepare, r2_cache, toolchain, workspace
from qatlib_env.file_lock import locked_file
from tests._git_fixture import snapshot
from tests._toolchain_fixture import toolchain_env


def _write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def test_native_revision_maps_warm_preparation_with_no_local_oleans(tmp_path):
    project = tmp_path / "project"
    dep = project / ".lake/packages/Dependency"
    dep.mkdir(parents=True)
    cache = tmp_path / "cache"
    env = {**os.environ, **toolchain_env(project, tmp_path / "elan"), "LAKE_CACHE_DIR": str(cache)}
    subprocess.run(["git", "init", "-q", str(dep)], check=True)
    _write(dep / "lakefile.toml", 'name="Dependency"\n[[lean_lib]]\nname="Dependency"\n')
    _write(dep / "Dependency/Shared.lean", "def value := 1\n")
    rev = snapshot(dep)
    _write(project / ".gitignore", ".lake/\n")
    _write(project / "lakefile.toml", 'name="Example"\n[[lean_lib]]\nname="Example"\n')
    for index in range(20):
        _write(project / f"Example/M{index}.lean", f"def item{index} := {index}\n")
    _write(project / "lake-manifest.json", json.dumps({"packages": [
        {"name": "Dependency", "url": "https://example.test/owner/dep", "rev": rev, "type": "git"}]}))
    subprocess.run(["git", "init", "-q", str(project)], check=True)
    head = snapshot(project)
    artifact = "ddd4b68ca2dd73b1.ltar"
    _write(cache / "artifacts" / artifact, "bytes")
    for scope, revision, count in (("Example", head, 20), ("Dependency", rev, 1)):
        rows = []
        for index in range(count):
            key = f"{index:016x}"
            rows.append(json.dumps([key, {"l": artifact}]))
            _write(cache / "outputs" / scope / f"{key}.json",
                   json.dumps({"schemaVersion": "2026-02-25", "data": {"l": artifact}}))
        _write(cache / "revisions" / scope / (revision + ".jsonl"),
               '"2026-03-17"\n' + "\n".join(rows) + "\n")
    assert not list(project.rglob("*.olean"))
    assert prepare.prepare(project, env, offline=True)["cold_modules"] == 0
    (cache / "outputs/Example/0000000000000000.json").rename(cache / "missing-output.json")
    with pytest.raises(admission.CacheError, match="20 cold modules"):
        prepare.prepare(project, env, offline=True)


def test_warm_artifact_restore_keeps_origin_and_avoids_checkpoint(tmp_path, monkeypatch, capsys):
    mirror = tmp_path / "mirror.git"
    origin = tmp_path / ".lake/packages/Dependency/.git/config"
    _write(origin, f'[remote "origin"]\n\turl = {mirror.as_posix()}\n')
    before = origin.read_bytes()
    cache = tmp_path / "cache"
    artifact = cache / "artifacts/ddd4b68ca2dd73b1.ltar"
    artifact.parent.mkdir(parents=True)
    artifact.write_bytes(b"bytes")
    manifest = tmp_path / "outputs.jsonl"
    _write(manifest, '"2026-03-17"\n["1111111111111111","ddd4b68ca2dd73b1.ltar"]\n')
    url_map = json.dumps({"Dependency": str(mirror)})
    env = {"LAKE_CACHE_DIR": str(cache), "LAKE_PKG_URL_MAP": url_map}
    child = Mock(side_effect=AssertionError("unexpected Lake, checkpoint or remote request"))
    monkeypatch.setattr(r2_cache, "_run", child)
    monkeypatch.setattr(prepare, "_fetch_artifacts", child)
    prepare._restore_artifacts(tmp_path, manifest, {}, "fixture", env, "Dependency")
    output = capsys.readouterr()
    assert "remote URL changed" not in output.out + output.err
    assert "LOCAL_CHECKPOINT" not in output.out + output.err
    assert origin.read_bytes() == before and env["LAKE_PKG_URL_MAP"] == url_map
    child.assert_not_called()


def _mirror_project(path):
    _write(path / "lake-manifest.json", json.dumps({"packages": [
        {"name": "Example", "type": "git", "url": "https://example.test/repo", "rev": "a" * 40}]}))


def test_package_mirror_starts_only_one_clone_across_worktrees(tmp_path, monkeypatch):
    trees = [tmp_path / "first", tmp_path / "second"]
    for tree in trees:
        _mirror_project(tree)
    env = {"QATLIB_PKG_MIRROR": str(tmp_path / "mirror")}
    monkeypatch.setattr(workspace, "usable_git_mirror", lambda candidate, *_: candidate.is_dir())
    clones = []

    def git(args, **_):
        if args[0] == "clone":
            clones.append(args[-1])
            time.sleep(0.1)
            Path(args[-1]).mkdir()
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(workspace, "_git_result", git)
    with ThreadPoolExecutor(max_workers=2) as executor:
        list(executor.map(lambda tree: workspace.ensure_pkg_mirror(tree, env), trees))
    assert len(clones) == 1
    assert (tmp_path / "mirror/.qatlib-locks/example.lock").is_file()


def test_mirror_warning_contains_git_stderr_without_credentials(tmp_path, monkeypatch, capsys):
    project = tmp_path / "project"
    _mirror_project(project)
    monkeypatch.setattr(workspace, "_git_result", Mock(side_effect=subprocess.CalledProcessError(
        128, ["git", "clone"], stderr="fatal: Failed to connect, token=fixture-credential")))
    workspace.ensure_pkg_mirror(project, {"QATLIB_PKG_MIRROR": str(tmp_path / "mirror"),
                                          "EXAMPLE_TOKEN": "fixture-credential"})
    err = capsys.readouterr().err
    assert "Failed to connect" in err and "fixture-credential" not in err


@pytest.mark.parametrize("stderr", ["Failed to connect", "Connection timed out", "Could not resolve host",
                                    "Recv failure", "TLS handshake failed"])
def test_resolve_deps_reports_transient_transport_failure(tmp_path, monkeypatch, stderr):
    _mirror_project(tmp_path)
    env = toolchain_env(tmp_path, tmp_path / "elan")
    monkeypatch.setattr(workspace, "command_environment", lambda _p, env, *_: env)
    monkeypatch.setattr(workspace, "run", Mock(side_effect=subprocess.CalledProcessError(
        1, ["lake", "resolve-deps"], stderr=stderr)))
    with pytest.raises(admission.CacheTransportError, match=stderr) as caught:
        workspace.resolve_dependencies(tmp_path, env)
    assert caught.value.result_fields["retryable"]


@pytest.fixture
def offline_project(tmp_path):
    project = tmp_path / "project"
    source = tmp_path / "mirror with spaces/.lake/packages/Dependency"
    _write(source / "lakefile.toml", 'name = "Dependency"\n')
    _write(source / "Dependency.lean", "def example := 7\n")
    subprocess.run(["git", "init", "-q", str(source)], check=True)
    subprocess.run(["git", "-C", str(source), "remote", "add", "origin",
                    "https://example.test/owner/dependency.git"], check=True)
    snapshot(source)
    # Keep an older blob that the locked snapshot no longer uses.
    _write(source / "Dependency.lean", "def example := 8\n")
    rev = snapshot(source)
    subprocess.run(["git", "-C", str(source), "config", "uploadpack.allowFilter", "true"], check=True)
    _write(project / "lakefile.toml",
           'name = "Example"\nrestoreAllArtifacts = false\n[[require]]\n'
           'name = "Dependency"\ngit = "https://example.test/owner/dependency"\n'
           '[[require]]\nname = "Local"\npath = "local"\n')
    _write(project / "local/lakefile.toml", 'name = "Local"\n')
    _write(project / "lake-manifest.json", json.dumps({
        "version": "1.2.0", "packagesDir": ".lake/packages", "name": "Example", "lakeDir": ".lake",
        "packages": [
            {"name": "Dependency", "type": "git", "url": "https://example.test/owner/dependency",
             "rev": rev, "inherited": False, "configFile": "lakefile.toml"},
            {"name": "Local", "type": "path", "dir": "local", "inherited": False, "configFile": "lakefile.toml"},
        ]}, indent=2) + "\n")
    env = {**os.environ, **toolchain_env(project, tmp_path / "elan"),
           "QATLIB_PKG_MIRROR": str(source.parents[2]), "LAKE_CACHE_DIR": ""}
    return project, source, env, rev


def _loose_object(source, revision):
    oid = subprocess.check_output(["git", "-C", str(source), "rev-parse", revision], text=True).strip()
    return source / ".git/objects" / oid[:2] / oid[2:]


def _truncate_loose_object(blob):
    blob.chmod(0o600)
    blob.write_bytes(blob.read_bytes()[:-5])


@pytest.mark.parametrize(("problem", "diagnostic"), [
    ("pin", "locked commit is absent"),
    ("snapshot-missing", "locked snapshot has missing or unreadable objects"),
    ("snapshot-corrupt", "locked snapshot has missing or unreadable objects"),
    ("parent-missing", "locked commit ancestry is corrupt or incomplete"),
    ("missing", "local repository is missing"),
    ("shallow", "shallow or unreadable"),
    ("promisor", "promisor or partial"),
    ("promisor-pack", "promisor pack"),
    ("alternate", "uses alternates"),
    ("http-alternate", "uses alternates"),
    ("grafts", "history uses grafts"),
    ("identity", "canonical repository identity does not match"),
    ("self", "self-referential Git origin"),
    ("network", "network URL or invalid local source"),
    ("later", "offline dependency Later"),
    ("unknown", "must map unique locked Git package names"),
    ("path", "offline path dependency Local is missing"),
])
def test_offline_preflights_all_sources_before_lake(offline_project, problem, diagnostic, monkeypatch):
    project, source, env, rev = offline_project
    manifest = project / "lake-manifest.json"
    lock = workspace.manifest(project)
    if problem == "pin":
        lock["packages"][0]["rev"] = "a" * 40
    elif problem == "snapshot-missing":
        _loose_object(source, "HEAD:Dependency.lean").rename(source / "fixture-blob")
    elif problem == "snapshot-corrupt":
        _truncate_loose_object(_loose_object(source, "HEAD:Dependency.lean"))
    elif problem == "parent-missing":
        subprocess.run(["git", "-C", str(source), "commit-graph", "write", "--reachable"], check=True)
        _loose_object(source, "HEAD^").rename(source / "fixture-parent")
    elif problem == "missing":
        source.rename(source.with_name("Unavailable"))
    elif problem == "shallow":
        _write(source / ".git/shallow", rev + "\n")
    elif problem == "promisor":
        subprocess.run(["git", "-C", str(source), "config", "remote.origin.promisor", "true"], check=True)
    elif problem == "promisor-pack":
        _write(source / ".git/objects/pack/pack-fixture.promisor", "")
    elif problem in ("alternate", "http-alternate"):
        name = "alternates" if problem == "alternate" else "http-alternates"
        _write(source / ".git/objects/info" / name, str(project / "other-objects") + "\n")
    elif problem == "grafts":
        _write(source / ".git/info/grafts", rev + "\n")
    elif problem in ("identity", "self"):
        origin = "https://example.test:8443/owner/dependency" if problem == "identity" else source.as_uri()
        subprocess.run(["git", "-C", str(source), "remote", "set-url", "origin", origin], check=True)
    elif problem == "network":
        env["LAKE_PKG_URL_MAP"] = json.dumps({"Dependency": "ssh://git@example.test/owner/dependency"})
    elif problem == "later":
        lock["packages"].append({"type": "git", "name": "Later", "rev": rev,
                                 "url": "https://example.test/owner/later"})
    elif problem == "unknown":
        env["LAKE_PKG_URL_MAP"] = '{"Unlisted":"file:///example/repo"}'
    else:
        lock["packages"][1]["dir"] = "absent"
    manifest.write_text(json.dumps(lock), encoding="utf-8")
    before = manifest.read_bytes()
    run = offline.supervisor.run

    def git_only(command, **options):
        assert command[0] == "git"
        return run(command, **options)

    monkeypatch.setattr(offline.supervisor, "run", git_only)
    for boundary in ("ensure_pkg_mirror", "command_environment"):
        monkeypatch.setattr(workspace, boundary, Mock(side_effect=AssertionError("unexpected online route")))
    with pytest.raises(admission.CacheError, match=diagnostic):
        prepare.prepare(project, env, offline=True, account=False)
    assert not (project / ".lake/packages").exists()
    assert manifest.read_bytes() == before


@pytest.mark.parametrize("damage", ["missing", "corrupt"])
@pytest.mark.parametrize("native_lake", [False, True], ids=["git-transport", "native-lake"])
def test_offline_history_damage_fails_during_local_materialization(
        offline_project, damage, native_lake, monkeypatch, capsys):
    project, source, env, rev = offline_project
    if native_lake:
        try:
            installed = toolchain.resolve_installed_toolchain(project, os.environ)
        except toolchain.ToolchainMissing:
            pytest.skip("native Lake 5 toolchain is not installed")
        env = installed.environment({**env, "ELAN_HOME": str(toolchain.elan_home(os.environ))})
    env["LAKE_PKG_URL_MAP"] = json.dumps({"Dependency": source.as_uri()})
    blob = _loose_object(source, "HEAD^:Dependency.lean")
    if damage == "missing":
        blob.rename(source / "fixture-historical-blob")
    else:
        _truncate_loose_object(blob)
    manifest = project / "lake-manifest.json"
    before = manifest.read_bytes()
    target = project / ".lake/packages/Dependency"
    started = []
    run = offline.supervisor.run

    def resolve(command, **options):
        if command[0] == "git":
            return run(command, **options)
        assert command[1:] == ["resolve-deps"]
        child = options["env"]
        assert child["GIT_ALLOW_PROTOCOL"] == "file"
        assert child["GIT_NO_LAZY_FETCH"] == "1"
        url = json.loads(child["LAKE_PKG_URL_MAP"])["Dependency"]
        assert url == source.as_uri()
        started.append(command)
        if native_lake:
            return run(command, **options)
        for args in (["init", "-q", str(target)],
                     ["-C", str(target), "remote", "add", "origin", url],
                     ["-C", str(target), "fetch", "--filter=tree:0", "origin", rev]):
            subprocess.run(["git", *args], cwd=project, env=child, check=True,
                           capture_output=True, text=True, encoding="utf-8")
        pytest.fail("Git unexpectedly fetched damaged history")

    monkeypatch.setattr(offline.supervisor, "run", resolve)
    for boundary in ("ensure_pkg_mirror", "command_environment"):
        monkeypatch.setattr(workspace, boundary, Mock(side_effect=AssertionError("unexpected online route")))
    with patch.dict(os.environ, env, clear=True):
        assert qatlib_main(["prepare", "--project", str(project), "--hook", "--offline", "--json"]) == 69
    failure = json.loads(capsys.readouterr().out)
    assert failure["category"] == "cache_admission"
    assert "offline Lake could not resolve locked dependencies" in failure["detail"]
    assert len(started) == 1 and target.is_dir()
    assert manifest.read_bytes() == before
    assert prepare.read_receipt(project, env)["status"] == "absent"


@pytest.mark.parametrize(("result_kind", "error"), [
    ("wrong_head", "did not materialize the locked dependencies"),
    ("rewritten_manifest", "changed lake-manifest.json"),
])
def test_offline_checks_actual_lake_output(offline_project, result_kind, error, monkeypatch):
    project, source, env, _ = offline_project
    run = offline.supervisor.run

    def child(command, **options):
        if command[0] == "git":
            return run(command, **options)
        if result_kind == "rewritten_manifest":
            path = project / "lake-manifest.json"
            path.write_bytes(path.read_bytes() + b" ")
        else:
            checkout = project / ".lake/packages/Dependency"
            subprocess.run(["git", "clone", "-q", str(source), str(checkout)], check=True)
            subprocess.run(["git", "-C", str(checkout), "checkout", "-q", "--detach", "HEAD^"], check=True)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(offline.supervisor, "run", child)
    with pytest.raises(admission.CacheError, match=error):
        prepare.prepare(project, env, offline=True, account=False, hook=True)
    assert prepare.read_receipt(project, env)["status"] == "absent"


@pytest.mark.parametrize("busy", ["worktree", "mirror"])
def test_offline_hook_reports_lock_timeout_without_overwriting_another_receipt(offline_project, busy):
    project, source, env, _ = offline_project
    env["QATLIB_HOOK_TIMEOUT"] = "0.2"
    canonical = project / ".lake/qatlib/prepare-receipt.json"
    if busy == "worktree":
        _write(canonical, '{"status":"ready"}\n')
        lock = project / ".lake/.prepare.lock"
    else:
        lock = workspace.mirror_lock_path(source.parents[2], "Dependency")
    with locked_file(lock):
        result = prepare.prepare(project, env, offline=True, hook=True, account=False)
    stage = "worktree-lock" if busy == "worktree" else "dependency-resolution"
    assert result["status"] == "deferred" and result["deferred"] == [stage]
    receipt = json.loads(Path(result["receipt"]).read_text())
    assert receipt["ready_for"] == {"locked_dependencies": False, "warm_cache": False}
    if busy == "worktree":
        assert canonical.read_text() == '{"status":"ready"}\n'
        assert Path(result["receipt"]) != canonical
    else:
        assert Path(result["receipt"]) == canonical
    assert not (project / ".lake/packages").exists()


def test_offline_hook_reports_lake_timeout_and_releases_locks(offline_project, monkeypatch):
    project, source, env, _ = offline_project
    run = offline.supervisor.run
    started = []

    def expire(command, **options):
        if command[0] == "git":
            return run(command, **options)
        started.append(command)
        for lock in (project / ".lake/.prepare.lock", workspace.mirror_lock_path(source.parents[2], "Dependency")):
            with pytest.raises(BlockingIOError), locked_file(lock, blocking=False):
                pytest.fail("expected materialization to hold both locks")
        raise subprocess.TimeoutExpired(command, 0)

    monkeypatch.setattr(offline.supervisor, "run", expire)
    result = prepare.prepare(project, env, offline=True, hook=True, account=False)
    assert len(started) == 1 and started[0][1] == "resolve-deps"
    assert result["status"] == "deferred" and result["deferred"] == ["dependency-resolution"]
    assert result["ready_for"] == {"locked_dependencies": False, "warm_cache": False}
    assert prepare.read_receipt(project, env)["preparation_status"] == "deferred"
    with locked_file(project / ".lake/.prepare.lock", blocking=False), \
            locked_file(workspace.mirror_lock_path(source.parents[2], "Dependency"), blocking=False):
        assert not (project / ".lake/packages").exists()


def test_native_lake_offline_materializes_missing_pin_and_keeps_warm_checkouts(offline_project, monkeypatch):
    project, source, env, rev = offline_project
    try:
        installed = toolchain.resolve_installed_toolchain(project, os.environ)
    except toolchain.ToolchainMissing:
        pytest.skip("native Lake 5 toolchain is not installed")
    env = installed.environment({**env, "ELAN_HOME": str(toolchain.elan_home(os.environ))})
    warm = project / ".lake/packages/Already"
    subprocess.run(["git", "clone", "-q", str(source), str(warm)], check=True)
    _write(warm / "lakefile.toml", 'name = "Already"\n')
    warm_revision = snapshot(warm)
    _write(warm / "notice.txt", "untracked fixture text\n")
    before_config = (warm / ".git/config").read_bytes()
    lakefile = project / "lakefile.toml"
    lakefile.write_text(lakefile.read_text() + '[[require]]\nname = "Already"\n'
                        'git = "https://example.test/owner/already"\n', encoding="utf-8")
    lock = workspace.manifest(project)
    lock["packages"].append({"name": "Already", "type": "git", "url": "https://example.test/owner/already",
                             "rev": warm_revision, "inherited": False, "configFile": "lakefile.toml"})
    manifest = project / "lake-manifest.json"
    manifest.write_text(json.dumps(lock, indent=2) + "\n", encoding="utf-8")
    before = manifest.read_bytes()
    env["LAKE_PKG_URL_MAP"] = json.dumps({"Dependency": source.as_uri()})
    for boundary in ("ensure_pkg_mirror", "command_environment"):
        monkeypatch.setattr(workspace, boundary, Mock(side_effect=AssertionError("unexpected online route")))
    result = prepare.prepare(project, env, offline=True, hook=True, account=False)
    assert result["ready_for"]["locked_dependencies"]
    target = project / ".lake/packages/Dependency"
    assert workspace.git_head(target) == rev
    assert workspace.git_head(warm) == warm_revision
    assert (warm / ".git/config").read_bytes() == before_config
    assert (warm / "notice.txt").is_file()
    assert (project / "local/lakefile.toml").read_text() == 'name = "Local"\n'
    assert manifest.read_bytes() == before
    assert not (target / ".git/objects/info/alternates").exists()
    del env["LAKE_PKG_URL_MAP"]
    source.rename(source.with_name("Unavailable"))
    run = offline.supervisor.run

    def git_only(command, **options):
        assert command[0] == "git"
        return run(command, **options)

    monkeypatch.setattr(offline.supervisor, "run", git_only)
    assert prepare.prepare(project, env, offline=True, hook=True, account=False)["ready_for"]["locked_dependencies"]
    assert (warm / ".git/config").read_bytes() == before_config
    assert manifest.read_bytes() == before
