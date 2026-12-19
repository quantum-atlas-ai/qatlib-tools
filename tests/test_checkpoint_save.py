"""Offline checkpoint policy tests. All compiler children are test doubles."""
from pathlib import Path
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from qatlib.env import checkpoint, prepare, workspace


@pytest.fixture
def task(tmp_path, monkeypatch):
    project = tmp_path / "consumer"
    project.mkdir()
    (project / "lean-toolchain").write_text("leanprover/lean4:v4.35.0\n")
    (project / "lakefile.toml").write_text('name="Example"\n[[lean_lib]]\nname="Example"\n')
    (project / "Example.lean").write_text("def item := 1\n")
    env = {"LAKE_CACHE_DIR": str(tmp_path / "cache"), "LAKE_ARTIFACT_CACHE": "true"}
    monkeypatch.setattr(subprocess, "Popen", Mock(side_effect=AssertionError("unexpected process")))
    monkeypatch.setattr("qatlib.project.git.linked_primary", Mock(return_value=None))
    monkeypatch.setattr("qatlib.project.config.load_config", Mock(return_value=SimpleNamespace(profile={})))
    monkeypatch.setattr(workspace, "_uses_toolchain", lambda *_: False)
    monkeypatch.setattr(workspace, "environment", Mock(return_value=env))
    monkeypatch.setattr(workspace, "_admit", Mock(return_value={"reasons": []}))
    monkeypatch.setattr(workspace, "_managed_child", Mock(return_value=SimpleNamespace(stdout="ok")))
    monkeypatch.setattr(prepare, "prepare", Mock())
    return project, env


@pytest.mark.parametrize(("flag", "outcomes"), [
    ([], (True, True)),
    (["--checkpoint-on-failure"], (False, True)),
    (["--no-checkpoint-save"], (False, False)),
])
@pytest.mark.parametrize("error", [None, subprocess.CalledProcessError(17, "lake"),
                                   KeyboardInterrupt(), subprocess.TimeoutExpired("lake", 5)])
def test_checkpoint_policy_keeps_child_outcome(task, monkeypatch, flag, outcomes, error):
    project, env = task
    scan = Mock(return_value=True)
    save = Mock(return_value={})
    monkeypatch.setattr(checkpoint, "has_new_trace", scan)
    monkeypatch.setattr(checkpoint, "capture", save)
    workspace._managed_child.side_effect = error
    command = ["lake", "build", "Example"]
    args = ["--project", str(project), "run", "--no-prepare", "--allow-local-heavy",
            "--reserve-full-budget", *flag, "--", *command]
    if error is None:
        assert workspace.main(args) == 0
    else:
        with pytest.raises(type(error)) as caught:
            workspace.main(args)
        assert caught.value is error
        if isinstance(error, subprocess.CalledProcessError):
            assert error.returncode == 17 and error.qatlib_command == command
    assert scan.call_count == save.call_count == int(outcomes[error is not None])
    prepare.prepare.assert_not_called()
    workspace._admit.assert_called_once()
    assert workspace._admit.call_args.kwargs["reserve_full_budget"]
    workspace._managed_child.assert_called_once()
    assert workspace._managed_child.call_args.args[0] == command
    effective = workspace._managed_child.call_args.kwargs["env"]
    assert all(effective[k] == v for k, v in env.items())


def test_skip_save_does_not_suppress_preparation(task, monkeypatch):
    project, _ = task
    scan = Mock()
    monkeypatch.setattr(checkpoint, "has_new_trace", scan)
    assert workspace.main(["--project", str(project), "run", "--allow-local-heavy",
                           "--no-checkpoint-save", "--", "lake", "build"]) == 0
    prepare.prepare.assert_called_once()
    scan.assert_not_called()


def test_conflicting_policies_fail_before_work(task):
    project, env = task
    with pytest.raises(SystemExit) as exc:
        workspace.main(["--project", str(project), "run", "--checkpoint-on-failure",
                        "--no-checkpoint-save", "--", "lake", "build"])
    assert exc.value.code == 2
    with pytest.raises(ValueError, match="checkpoint_on_failure"):
        workspace.run(["lake", "build"], cwd=project, env=env, save_checkpoint=False,
                      checkpoint_on_failure=True)
    workspace._managed_child.assert_not_called()
    prepare.prepare.assert_not_called()


def test_in_place_preserves_artifacts_and_existing_archive(task):
    project, env = task
    build = project / ".lake/build"
    paths = [build / "lib/lean" / ("Example." + ext) for ext in ("olean", "ilean", "trace")]
    paths.append(build / "ir/Example.c")
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"depHash":"first"}' if path.suffix == ".trace" else "first")
    original = checkpoint.capture(project, env)
    assert original["modules"] == 1
    archive = Path(env["LAKE_CACHE_DIR"]) / "checkpoints" / (original["identity"] + ".zip")
    fingerprint = archive.read_bytes(), archive.stat().st_mtime_ns

    def failing_child(*args, **kwargs):
        paths[0].write_text("second")
        paths[2].write_text('{"depHash":"second"}')
        raise subprocess.CalledProcessError(3, "lake")

    workspace._managed_child.side_effect = failing_child
    with pytest.raises(subprocess.CalledProcessError):
        workspace.run(["lake", "build"], cwd=project, env=env, save_checkpoint=False)
    assert paths[0].read_text() == "second" and paths[2].read_text() == '{"depHash":"second"}'
    assert (archive.read_bytes(), archive.stat().st_mtime_ns) == fingerprint
    clean = project.with_name("fresh")
    clean.mkdir()
    for path in project.iterdir():
        if path.is_file():
            (clean / path.name).write_bytes(path.read_bytes())
    assert checkpoint.restore(clean, env)["modules"] == 1
    assert (clean / ".lake/build/lib/lean/Example.olean").read_text() == "first"


@pytest.mark.parametrize(("flag", "calls"), [
    ([], 1),
    (["--checkpoint-on-failure"], 0),
    (["--no-checkpoint-save"], 0),
])
def test_installed_build_command(task, monkeypatch, flag, calls):
    from qatlib.cli import main
    from qatlib.env import toolchain

    project, env = task
    installed = SimpleNamespace(environment=lambda values: values)
    monkeypatch.setattr(toolchain, "resolve_installed_toolchain", Mock(return_value=installed))
    monkeypatch.setattr(prepare, "_locked_dependencies", Mock(return_value=True))
    monkeypatch.setattr(checkpoint, "has_new_trace", Mock(return_value=True))
    monkeypatch.setattr(checkpoint, "capture", Mock(return_value={}))
    args = ["build", "--no-prepare", "--allow-local-heavy", "--project", str(project), *flag, "Example"]
    assert main(args) == 0
    assert workspace._managed_child.call_args.args[0] == ["lake", "build", "Example"]
    assert checkpoint.capture.call_count == calls
    prepare._locked_dependencies.assert_called_once()
    prepare.prepare.assert_not_called()
    workspace._managed_child.side_effect = subprocess.CalledProcessError(1, "lake")
    assert main(args) == 1
    assert checkpoint.capture.call_count == calls + int("--no-checkpoint-save" not in flag)
    assert workspace._admit.call_count == 2
    assert workspace._managed_child.call_args.kwargs["env"] == env


def test_missing_dependencies_still_stop_fast_retry(task, monkeypatch):
    from qatlib.cli import main
    from qatlib.env import toolchain

    project, _ = task
    installed = SimpleNamespace(environment=lambda values: values)
    monkeypatch.setattr(toolchain, "resolve_installed_toolchain", Mock(return_value=installed))
    monkeypatch.setattr(prepare, "_locked_dependencies", Mock(return_value=False))
    assert main(["build", "--no-prepare", "--no-checkpoint-save", "--project", str(project), "Example"]) != 0
    prepare._locked_dependencies.assert_called_once()
    workspace._managed_child.assert_not_called()


def test_in_place_option_does_not_authorize_full_reservation(task):
    from qatlib.env.admission import ResourceError

    project, _ = task
    with pytest.raises(ResourceError):
        workspace.main(["--project", str(project), "run", "--no-prepare", "--no-checkpoint-save",
                        "--reserve-full-budget", "--", "lake", "build", "Example"])
    workspace._managed_child.assert_not_called()
    workspace.environment.assert_not_called()
