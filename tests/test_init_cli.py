"""Exercise init through its public CLI and force races at the commit boundary."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import importlib
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import tomllib

import pytest

from qatlib.cli import main
from qatlib.env import toolchain
from qatlib.init import presets
from qatlib.init.plan import LOCK, InitConflict, build_plan
from qatlib.project.config import load_config
from qatlib.project.inheritance import group


TC = "leanprover/lean4:v4.35.0"


def invoke(capsys, *args, code=0):
    assert main(["init", *map(str, args), "--json"]) == code
    output = capsys.readouterr()
    report = json.loads(output.out)
    assert (report["schema"], report["command"], report["exit_code"]) == (1, "init", code)
    assert isinstance(report["data"], dict) and isinstance(report["diagnostics"], list)
    return report["data"]


def project_files(root):
    return {path.name: path.read_bytes() for path in root.iterdir() if path.is_file()}


def existing(root, *, dsl=False, lakefile=None, lock=True):
    name = "lakefile.lean" if dsl else "lakefile.toml"
    text = "import Lake\nopen Lake DSL\npackage Sample\n" if dsl else 'name = "Sample"\n'
    (root / name).write_bytes((lakefile if lakefile is not None else text).encode())
    (root / "lean-toolchain").write_text(TC + "\n", encoding="utf-8")
    if lock:
        (root / "lake-manifest.json").write_text(json.dumps({
            "version": "1.3.0", "name": "Sample", "packages": [], "lakeDir": ".lake",
            "packagesDir": ".lake/packages", "fixedToolchain": False,
        }), encoding="utf-8")
    (root / "Sample.lean").write_text("def original := 42\n", encoding="utf-8")


@pytest.mark.parametrize("preset", ["qatlib", "minimal"])
@pytest.mark.parametrize("existing_directory", [True, False])
def test_create_both_presets_offline_and_idempotent(tmp_path, capsys, monkeypatch, preset, existing_directory):
    root = tmp_path / "Sample"
    if existing_directory:
        root.mkdir()
    monkeypatch.setenv("ELAN_HOME", str(tmp_path / "missing-elan"))
    run = subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("offline init ran a subprocess"))
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **kw: pytest.fail("offline init used the network"))
    options = [] if preset == "qatlib" else ["--preset", preset]
    preview = invoke(capsys, root, *options, "--dry-run")
    report = invoke(capsys, root, *options)
    assert preview["plan_digest"] == report["plan_digest"]
    assert preview["writes"] == [] and report["writes"] == preview["planned_writes"]
    assert report["mode"] == "create" and report["preset"] == preset
    assert report["toolchain"] == TC and toolchain.locked_toolchain(root) == TC
    files = project_files(root)
    assert set(files) == {"lean-toolchain", "lakefile.toml", "lake-manifest.json",
                          "qatlib.toml", "lake-cache.toml", "Sample.lean"}
    conf = tomllib.loads(files["lakefile.toml"].decode())
    lock = json.loads(files["lake-manifest.json"])
    policy = tomllib.loads(files["qatlib.toml"].decode())
    cache = tomllib.loads(files["lake-cache.toml"].decode())
    assert conf["name"] == lock["name"] == "Sample"
    assert conf["defaultTargets"] == ["Sample"]
    assert conf["enableArtifactCache"] and not conf["restoreAllArtifacts"]
    assert policy["schema"] == 1 and policy["defaults"]["profile"] == "local"
    assert policy["prepare"]["hook"] == {"profile": "local", "offline": True}
    assert policy["profiles"]["local"]["build_targets"] == ["Sample"]
    if preset == "qatlib":
        require = conf["require"][0]
        direct = [entry for entry in lock["packages"] if not entry["inherited"]]
        assert len(direct) == 1 and len(lock["packages"]) > 1
        assert require["name"] == direct[0]["name"] == "Qatlib"
        assert require["git"] == direct[0]["url"] == presets.URL
        assert require["rev"] == direct[0]["rev"] == direct[0]["inputRev"] == presets.PIN
        assert policy["extends"] == ["builtin:qatlib"]
        assert "defaultUploadService" not in cache["cache"]
        assert [entry["name"] for entry in cache["cache"]["service"]] == ["qatlib-r2"]
        imports = [line for line in files["Sample.lean"].decode().splitlines() if "import " in line]
        assert imports == [f"import {presets.PROBE_MODULE}"]
        assert presets.PROBE_MODULE == "Qatlib.Concepts.Circuit.Reversible.QuantumCircuit.ReversibleCopy.Bennett"
        assert b"Qatlib.Concepts.QuantumCircuit.Bennett.bennett_gate_count g c" in files["Sample.lean"]
    else:
        assert "require" not in conf and not lock["packages"] and policy["extends"] == [] and cache == {}
        assert files["Sample.lean"].startswith(b"import Init\n")
    retry = invoke(capsys, root, *options)
    assert retry["mode"] == "adopt" and retry["writes"] == [] and project_files(root) == files
    assert not (tmp_path / "missing-elan").exists() and not (root / ".lake").exists()
    monkeypatch.setattr(subprocess, "run", run)
    effective = load_config(root, {})
    assert effective.profile["build_targets"] == ["Sample"]
    if preset == "qatlib":
        # prepare restores dependencies without querying a cache for the unpublished root.
        assert group(effective.exports, "packages", "Sample") == {"enabled": False}
        assert group(effective.exports, "packages", "Qatlib")["provider"] == "lake"


@pytest.mark.parametrize("dsl", [False, True])
def test_adopt_writes_only_tools_config(tmp_path, capsys, dsl):
    existing(tmp_path, dsl=dsl)
    original = project_files(tmp_path)
    result = invoke(capsys, tmp_path)
    assert result["mode"] == "adopt" and result["package_name"] == "Sample"
    assert result["preset"] == "minimal"
    assert [entry["path"] for entry in result["writes"]] == [str(tmp_path / "qatlib.toml")]
    assert {name: (tmp_path / name).read_bytes() for name in original} == original
    assert not (tmp_path / "lake-cache.toml").exists()


@pytest.mark.parametrize("filename", ["qatlib-env.toml", "pyproject.toml", "python/pyproject.toml"])
def test_adopt_preserves_existing_policy(tmp_path, capsys, filename):
    existing(tmp_path)
    path = tmp_path / filename
    path.parent.mkdir(exist_ok=True)
    path.write_text("[tool.qatlib-env]\njobs = 2\n", encoding="utf-8")
    report = invoke(capsys, tmp_path)
    assert report["config_sources"] == [filename] and report["writes"] == []
    assert not (tmp_path / "qatlib.toml").exists()


@pytest.mark.parametrize("text", [
    '# Keep this comment\nname = "Sample"',
    'name = "Sample"\r\nrequire = []\r\n',
    'name = "Sample"\n\n[[require]]\nname = "Qatlib"\ngit = "' + presets.URL + '"\nrev = "main" # Keep this comment\n',
    'name = "Sample"\n\n[[require]]\nname = "Qatlib"\ngit = "' + presets.URL + '"\n',
])
def test_adopt_toml_patch_is_applicable_and_preserves_project(tmp_path, capsys, text):
    existing(tmp_path, lakefile=text)
    before = project_files(tmp_path)
    report = invoke(capsys, tmp_path, "--preset", "qatlib", "--dry-run")
    patch = report["patches"][0]
    assert report["status"] == "patch_required"
    assert patch["before_sha256"] == hashlib.sha256(before["lakefile.toml"]).hexdigest()
    assert patch["toolchain"] == TC and presets.PIN in patch["diff"]
    assert any(item.get("command") == "lake --keep-toolchain update Qatlib" for item in report["conflicts"])
    assert not report["writes"]
    applied = invoke(capsys, tmp_path, "--preset", "qatlib", code=1)
    assert applied["patches"] == report["patches"] and project_files(tmp_path) == before
    subprocess.run(["git", "apply", "--whitespace=nowarn", "-"], input=patch["diff"].encode(),
                   cwd=tmp_path, check=True, capture_output=True)
    new = (tmp_path / "lakefile.toml").read_bytes().decode()
    assert tomllib.loads(new)["require"][0]["rev"] == presets.PIN
    if "# Keep this comment" in text:
        assert "# Keep this comment" in new
    missing_lock = invoke(capsys, tmp_path, "--preset", "qatlib", code=1)
    assert missing_lock["status"] == "patch_required" and not missing_lock["patches"]
    assert not (tmp_path / "qatlib.toml").exists()


def test_adopt_dsl_stays_opaque_and_reports_exact_pin(tmp_path, capsys):
    existing(tmp_path, dsl=True, lakefile="this intentionally is not parsed by init")
    before = project_files(tmp_path)
    result = invoke(capsys, tmp_path, "--preset", "qatlib", code=1)
    assert result["status"] == "patch_required" and result["patches"] == []
    assert presets.PIN in result["detail"] and presets.URL in result["detail"]
    assert "lake --keep-toolchain update Qatlib" in result["detail"]
    assert project_files(tmp_path) == before


def test_adopt_rejects_same_name_different_repository(tmp_path, capsys):
    existing(tmp_path, lakefile='name = "Sample"\n[[require]]\nname = "Qatlib"\ngit = "https://example.org/Qatlib"\n')
    original = project_files(tmp_path)
    result = invoke(capsys, tmp_path, "--preset", "qatlib", code=1)
    assert "different source" in result["detail"] and result["patches"] == []
    assert project_files(tmp_path) == original


def test_missing_toolchain_requires_review(tmp_path, capsys):
    (tmp_path / "lakefile.toml").write_text('name = "Sample"\n', encoding="utf-8")
    data = invoke(capsys, tmp_path, code=1)
    assert data["status"] == "patch_required" and data["conflicts"][0]["path"].endswith("lean-toolchain")
    assert not (tmp_path / "qatlib.toml").exists()


def test_invalid_syntax_and_project_paths_are_single_json_objects(tmp_path, capsys):
    assert invoke(capsys, "--preset", "unknown", code=2)["category"] == "usage"
    assert invoke(capsys, tmp_path / "missing" / "Sample", code=1)["category"] == "invalid_target"
    assert invoke(capsys, tmp_path, "--name", "CON", code=2)["category"] == "usage"
    (tmp_path / "User.lean").touch()
    report = invoke(capsys, tmp_path, code=1)
    assert report["category"] == "native_init_required" and "lake init" in report["detail"]
    (tmp_path / "lakefile.lean").touch()
    (tmp_path / "lakefile.toml").touch()
    assert invoke(capsys, tmp_path, code=1)["category"] == "ambiguous_lakefile"


def test_prepared_dry_run_never_calls_apply_or_prepare(tmp_path, capsys, monkeypatch):
    root = tmp_path / "Sample"
    monkeypatch.setattr("qatlib.init.apply.apply", lambda *a: pytest.fail("started writes"))
    monkeypatch.setattr("qatlib.init.prepare.run", lambda *a: pytest.fail("started prepare"))
    report = invoke(capsys, root, "--preset", "minimal", "--dry-run", "--prepare")
    assert report["status"] == "planned" and report["writes"] == []
    assert any(item["actor"] == "elan" and item["conditional"] for item in report["planned_writes"])
    assert list(tmp_path.iterdir()) == []


def test_empty_git_repo_metadata_is_read_only(tmp_path, capsys):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    git = tmp_path / ".git"
    before = {path.relative_to(git): path.read_bytes() for path in git.rglob("*") if path.is_file()}
    invoke(capsys, tmp_path, "--name", "Sample", "--preset", "minimal", "--dry-run")
    assert list(tmp_path.iterdir()) == [git]
    assert {path.relative_to(git): path.read_bytes() for path in git.rglob("*") if path.is_file()} == before
    invoke(capsys, tmp_path, "--name", "Sample", "--preset", "minimal")
    assert {path.relative_to(git): path.read_bytes() for path in git.rglob("*") if path.is_file()} == before


def test_tracked_project_files_protect_empty_worktree(tmp_path, capsys):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    config = tmp_path / "lakefile.toml"
    config.write_text('name = "UserProject"\n', encoding="utf-8")
    subprocess.run(["git", "add", "lakefile.toml"], cwd=tmp_path, check=True)
    config.unlink()
    before = (tmp_path / ".git/index").read_bytes()
    result = invoke(capsys, tmp_path, "--name", "Sample", "--preset", "minimal", code=1)
    assert result["category"] == "path_conflict"
    assert (tmp_path / ".git/index").read_bytes() == before
    assert not config.exists()


@pytest.mark.parametrize("no_color", [True, False])
def test_tty_prompts_and_color(tmp_path, capsys, monkeypatch, no_color):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setenv("TERM", "xterm")
    if no_color:
        monkeypatch.setenv("NO_COLOR", "")
    else:
        monkeypatch.delenv("NO_COLOR", raising=False)
    answers = iter(["minimal", "Other", "no", "yes"])

    def answer(label):
        print(label)
        return next(answers)

    monkeypatch.setattr("builtins.input", answer)
    root = tmp_path / "Sample"
    assert main(["init", str(root)]) == 0
    output = capsys.readouterr().out
    assert ("\x1b[" in output) is not no_color
    assert "Preset" in output and "Project name [Sample]" in output and "Apply this plan?" in output
    assert (root / "Other.lean").is_file()


@pytest.mark.parametrize("stop", [KeyboardInterrupt, EOFError, None])
def test_tty_cancel_before_lock_leaves_zero_residue(tmp_path, capsys, monkeypatch, stop):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr("qatlib.init.apply.apply", lambda *a: pytest.fail("acquired write lock"))

    def answer(label):
        if label.startswith("Apply"):
            assert list(tmp_path.iterdir()) == []
            if stop:
                raise stop
            return ""
        return "no"

    monkeypatch.setattr("builtins.input", answer)
    assert main(["init", str(tmp_path / "Sample"), "--preset", "minimal", "--name", "Sample"]) == 130
    assert "cancelled" in capsys.readouterr().err and list(tmp_path.iterdir()) == []


def test_tty_adopt_displays_existing_pin_and_policy_without_a_write_prompt(tmp_path, capsys, monkeypatch):
    root = tmp_path / "Sample"
    invoke(capsys, root, "--preset", "qatlib")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    prompts = []

    def answer(label):
        prompts.append(label)
        return ""

    monkeypatch.setattr("builtins.input", answer)
    assert main(["init", str(root)]) == 0
    output = capsys.readouterr().out
    assert f"Qatlib pin {presets.PIN}" in output and "Current configuration qatlib.toml" in output
    assert len(prompts) == 1 and "[no/yes]" in prompts[0]


@pytest.mark.parametrize(("stdin", "stdout", "flags"), [
    (False, True, []), (True, False, []), (True, True, ["--non-interactive"]),
    (True, True, ["--dry-run"]), (True, True, ["--json"]),
])
def test_parameter_mode_never_prompts(tmp_path, monkeypatch, stdin, stdout, flags):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: stdin)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: stdout)
    monkeypatch.setattr("builtins.input", lambda *a: pytest.fail("read stdin in parameter mode"))
    assert main(["init", str(tmp_path / "Sample"), "--preset", "minimal", *flags]) == 0


def test_prepare_failure_retains_project_writes_and_keeps_stdout_json(tmp_path, capsys, monkeypatch):
    def fail(args, project, env, lean_args, stages):
        assert args.command == "prepare" and args.install_toolchain
        assert (project / "Sample.lean").is_file()
        print("preparation child output")
        raise toolchain.ToolchainMissing("Lean not installed")

    monkeypatch.setattr("qatlib._commands.workspace.managed", fail)
    root = tmp_path / "Sample"
    report = invoke(capsys, root, "--preset", "minimal", "--prepare", code=78)
    assert report["prepare_result"]["status"] == "failed" and report["smoke_result"]["status"] == "skipped"
    assert {Path(item["path"]).name for item in report["writes"]} == set(project_files(root))
    assert LOCK not in project_files(root)


def test_previous_qatlib_seed_requires_review_to_upgrade(tmp_path, capsys):
    previous = "1b1363f8ea2d8eedd84e60cb2676cd6f7edebd42"
    root = tmp_path / "Sample"
    invoke(capsys, root)
    for name in ("lakefile.toml", "lake-manifest.json"):
        path = root / name
        path.write_bytes(path.read_bytes().replace(presets.PIN.encode(), previous.encode()))
    before = project_files(root)
    report = invoke(capsys, root)
    assert report["qatlib_revision"] == previous and report["writes"] == []
    change = invoke(capsys, root, "--preset", "qatlib", code=1)
    assert change["status"] == "patch_required" and change["writes"] == []
    assert presets.PIN in change["patches"][0]["diff"]
    assert project_files(root) == before


@pytest.mark.parametrize("adopt", [False, True])
def test_prepare_smoke_checks_the_selected_qatlib_module(tmp_path, capsys, monkeypatch, adopt):
    root = tmp_path / "Sample"
    if adopt:
        invoke(capsys, root)
        original = b"-- preserve user code\r\n"
        (root / "Sample.lean").write_bytes(original)
    calls = []

    def managed(args, project, env, lean_args, stages):
        calls.append(args.command)
        if args.command == "prepare":
            (project / ".lake").mkdir()
            return {"status": "ready"}
        assert args.command == "check" and args.no_prepare
        assert args.file.read_text(encoding="utf-8") == presets.probe(True)
        return {"status": "ok"}

    monkeypatch.setattr("qatlib._commands.workspace.managed", managed)
    report = invoke(capsys, root, "--prepare")
    assert calls == ["prepare", "check"]
    assert report["smoke_result"] == {"status": "passed", "module": presets.PROBE_MODULE}
    if adopt:
        assert (root / "Sample.lean").read_bytes() == original
    assert list((root / ".lake").iterdir()) == []


def test_prepare_smoke_uses_normal_cache_only_check(tmp_path, capsys, monkeypatch):
    existing(tmp_path, dsl=True)
    calls = []

    def managed(args, project, env, lean_args, stages):
        calls.append(args.command)
        if args.command == "prepare":
            (project / ".lake").mkdir()
            return {"status": "ready"}
        assert args.command == "check" and args.no_prepare
        assert args.file.read_text(encoding="utf-8").startswith("import Init\n")
        return {"status": "ok"}

    monkeypatch.setattr("qatlib._commands.workspace.managed", managed)
    report = invoke(capsys, tmp_path, "--prepare")
    assert calls == ["prepare", "check"]
    assert report["prepare_result"]["status"] == "ready" and report["smoke_result"]["status"] == "passed"
    assert list((tmp_path / ".lake").iterdir()) == []


@pytest.mark.parametrize("preexisting", [True, False])
def test_two_competing_plans_publish_once(tmp_path, preexisting):
    apply = importlib.import_module("qatlib.init.apply")
    root = tmp_path / "Sample"
    if preexisting:
        root.mkdir()
    plans = [build_plan(root, name=name, preset="minimal") for name in ("Alpha", "Beta")]
    start = threading.Barrier(2)

    def compete(plan):
        report = plan.report()
        start.wait(timeout=10)
        try:
            apply.apply(plan, report)
        except InitConflict:
            assert report["writes"] == []
            return False
        assert len(report["writes"]) == 6
        return True

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(compete, plans)) == [False, True]
    manifest = json.loads((root / "lake-manifest.json").read_bytes())
    assert {path.name for path in root.glob("*.lean")} == {manifest["name"] + ".lean"}
    assert list(tmp_path.iterdir()) == [root] and not (root / LOCK).exists()


def test_new_destination_appearing_at_rename_is_preserved(tmp_path, monkeypatch):
    apply = importlib.import_module("qatlib.init.apply")
    root = tmp_path / "Sample"
    plan = build_plan(root, preset="minimal")
    rename = apply._install_directory

    def race(staged, target):
        target.mkdir()
        rename(staged, target)

    monkeypatch.setattr(apply, "_install_directory", race)
    report = plan.report()
    with pytest.raises(InitConflict, match="already exists"):
        apply.apply(plan, report)
    assert report["writes"] == [] and list(root.iterdir()) == [] and list(tmp_path.iterdir()) == [root]


def test_existing_directory_commit_failure_rolls_back_only_owned_files(tmp_path, monkeypatch):
    apply = importlib.import_module("qatlib.init.apply")
    plan = build_plan(tmp_path, name="Sample", preset="minimal")
    link = os.link
    competing_content = b"user file from competing process\r\n"

    def race(source, target):
        if target.name == "qatlib.toml":
            target.write_bytes(competing_content)
        link(source, target)

    monkeypatch.setattr(os, "link", race)
    report = plan.report()
    with pytest.raises(FileExistsError):
        apply.apply(plan, report)
    assert report["writes"] == []
    assert project_files(tmp_path) == {"qatlib.toml": competing_content}
    assert not (tmp_path / LOCK).exists()


def test_incomplete_rollback_records_changed_file_for_recovery(tmp_path, monkeypatch):
    apply = importlib.import_module("qatlib.init.apply")
    plan = build_plan(tmp_path, name="Sample", preset="minimal")
    link = os.link

    def race(source, target):
        if target.name == "qatlib.toml":
            (tmp_path / "lean-toolchain").write_text("edited externally\n", encoding="utf-8")
            raise PermissionError("simulated filesystem error")
        link(source, target)

    monkeypatch.setattr(os, "link", race)
    report = plan.report()
    with pytest.raises(PermissionError):
        apply.apply(plan, report)
    assert (tmp_path / "lean-toolchain").read_text(encoding="utf-8") == "edited externally\n"
    receipt = Path(report["recovery"]["receipt_file"])
    assert json.loads(receipt.read_bytes())["paths"] == [str(tmp_path / "lean-toolchain")]
    assert not (tmp_path / ".lake").exists() and not (tmp_path / LOCK).exists()


@pytest.fixture(scope="session")
def prepared_uv_cache():
    # Resolve this before the per-test fixture isolates HOME and the XDG directories.
    value = subprocess.check_output(["uv", "cache", "dir"], text=True).strip()
    return str(Path(value).resolve(strict=True))


def test_clean_wheel_init_smoke(tmp_path, prepared_uv_cache):
    root = Path(__file__).resolve().parents[1]
    env = {k: v for k, v in os.environ.items() if k not in {"PYTHONHOME", "PYTHONPATH", "VIRTUAL_ENV"}}
    env["UV_CACHE_DIR"] = prepared_uv_cache
    env["UV_OFFLINE"] = "1"
    dist = tmp_path / "dist"
    subprocess.run(["uv", "build", "--no-build-isolation", "--python", sys.executable, "--out-dir", str(dist)],
                   cwd=root, env=env, capture_output=True, check=True)
    venv = tmp_path / "venv"
    subprocess.run(["uv", "venv", "--python", sys.executable, str(venv)], env=env, capture_output=True, check=True)
    bindir = venv / ("Scripts" if os.name == "nt" else "bin")
    exe = ".exe" if os.name == "nt" else ""
    python = bindir / f"python{exe}"
    wheel = next(dist.glob("qatlib-*.whl"))
    # Populate only the locked runtime requirements in this fresh environment.
    # The wheel installation still resolves its metadata, with network access disabled.
    subprocess.run(["uv", "sync", "--locked", "--no-dev", "--no-install-project", "--python", sys.executable],
                   cwd=root, env={**env, "UV_PROJECT_ENVIRONMENT": str(venv)}, check=True)
    subprocess.run(["uv", "pip", "install", "--offline", "--no-index", "--python", str(python), str(wheel)],
                   cwd=tmp_path, env=env, check=True)
    for preset in presets.PRESETS:
        target = tmp_path / (preset + "Demo")
        result = subprocess.run([str(bindir / f"qatlib{exe}"), "init", str(target), "--preset", preset, "--json"],
                                cwd=tmp_path, env=env, capture_output=True, check=True)
        assert json.loads(result.stdout)["data"]["preset"] == preset
        assert (target / "lake-manifest.json").is_file()
