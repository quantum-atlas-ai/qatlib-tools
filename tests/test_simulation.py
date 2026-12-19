"""Frozen promotion plans and native Lake verification in throwaway repositories."""
from __future__ import annotations

from contextlib import nullcontext
from copy import deepcopy
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from qatlib.cli import main
from qatlib.env import promotion, simulation, toolchain, workspace


pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="requires Git")
TOOLCHAIN = "leanprover/lean4:v4.35.0"
OLD = "module\npublic def legacy : Nat := 1\n"
VALUE = "module\n@[expose] public def candidateValue : Nat := 7\n"
PROBE = "module\nimport Provider\nexample : candidateValue = 7 := rfl\n"
AUDIT = """import Lean
import Provider

open Lean in
#eval show CoreM Unit from do
  let axioms ← collectAxioms ``candidateValue
  unless axioms.isEmpty do
    throwError "candidateValue uses unexpected axioms"
"""


def digest(data):
    return hashlib.sha256(data.encode() if isinstance(data, str) else data).hexdigest()


def git(repo, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="Fixture",
               GIT_AUTHOR_EMAIL="fixture@example.test", GIT_COMMITTER_NAME="Fixture",
               GIT_COMMITTER_EMAIL="fixture@example.test")
    return subprocess.run(["git", "-C", str(repo), "-c", "core.autocrlf=false", *args], check=True,
                          env=env, capture_output=True, text=True).stdout.strip()


def write(repo, path, value):
    dest = repo / path
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(value.encode() if isinstance(value, str) else value)


def commit(repo):
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "fixture snapshot")
    return git(repo, "rev-parse", "HEAD")


def commit_symlinks(repo, links, *files):
    if files:
        git(repo, "add", "--", *files)
    for path, target in links.items():
        # Put mode 120000 in the fixture index without requiring OS symlink privileges.
        write(repo, path, target)
        oid = git(repo, "hash-object", "-w", "--no-filters", "--", path)
        git(repo, "update-index", "--add", "--cacheinfo", f"120000,{oid},{path}")
    git(repo, "commit", "-qm", "fixture tracked symlinks")
    return git(repo, "rev-parse", "HEAD")


def manifest(name, packages):
    return json.dumps({"version": "1.3.0", "name": name, "packagesDir": ".lake/packages", "packages": packages})


def pin(name, repo, rev, *, inherited=False):
    return {"name": name, "type": "git", "url": repo.as_posix(), "rev": rev, "inputRev": rev,
            "scope": "", "inherited": inherited, "configFile": "lakefile.toml", "manifestFile": "lake-manifest.json",
            "subDir": None}


def project(root, name, lean, *, pins=(), config=""):
    root.mkdir()
    git(root, "init", "-q", "--template=")
    require = "".join(f'\n[[require]]\nname = "{entry["name"]}"\ngit = "{entry["url"]}"\nrev = "{entry["rev"]}"\n'
                      for entry in pins if not entry["inherited"])
    write(root, "lakefile.toml", f'name = "{name}"\ndefaultTargets = ["{name}"]\n' + config
          + f'\n[[lean_lib]]\nname = "{name}"\n' + require)
    write(root, "lean-toolchain", TOOLCHAIN + "\n")
    write(root, "lake-manifest.json", manifest(name, list(pins)))
    write(root, name + ".lean", lean)
    return root


@pytest.fixture
def sample(tmp_path):
    upstream = project(tmp_path / "provider", "Provider", OLD)
    write(upstream, "Audit.lean", AUDIT)
    old = commit(upstream)
    write(upstream, "Provider.lean", "module\npublic import Provider.Value\n")
    write(upstream, "Provider/Value.lean", VALUE)
    candidate = commit(upstream)
    downstream = project(tmp_path / "consumer", "Consumer", "module\npublic import Provider\n",
                         pins=[pin("Provider", upstream, old)])
    write(downstream, "Probe.lean", PROBE)
    write(downstream, "Consumer/Old.lean", OLD)
    commit(downstream)
    spec = {"schema": 1, "upstream": {"mode": "candidate", "source": {"kind": "git", "repo": "provider"}},
            "downstream": {"repo": "consumer", "package": "Provider",
                           "retire": [{"path": "Consumer/Old.lean", "sha256": digest(OLD)}],
                           "retired_modules": ["Consumer.Old"], "retired_names": ["Consumer.Old.legacy"]},
            "verification": {"upstream_targets": ["Provider"], "downstream_targets": ["Consumer"],
                             "probes": ["Probe.lean"], "conflict_roots": [{"local": "Consumer", "upstream": "Provider"}],
                             "axiom_audit": {"package_side": "upstream", "driver": "lean", "targets": ["candidateValue"],
                                             "path": "Audit.lean", "sha256": digest(AUDIT)},
                             "timeout_seconds": 120}}
    context = simulation.SimulationContext(tmp_path, {**os.environ, "QATLIB_HOME": str(tmp_path / "state-home"),
                                                       "XDG_STATE_HOME": str(tmp_path / "pool-home"),
                                                       "QATLIB_JOBS": "1", "QATLIB_LEAN_THREADS": "1"})
    return spec, context, upstream, downstream, old, candidate


def invoke(sample, monkeypatch, capsys, *args):
    spec, context, *_ = sample
    path = context.base_dir / "plan.json"
    path.write_text(json.dumps(spec), encoding="utf-8")
    monkeypatch.setenv("QATLIB_HOME", context.env["QATLIB_HOME"])
    code = main(["check", "--simulation", str(path), "--json", *args])
    return code, json.loads(capsys.readouterr().out)


def test_candidate_plan_and_cli_dry_run_are_read_only(sample, monkeypatch, capsys):
    from qatlib.env import locked_package_pool

    spec, context, upstream, _, _, candidate = sample
    parent_pool = context.base_dir / "must-not-touch"
    monkeypatch.setenv("QATLIB_LOCKED_PACKAGE_POOL", str(parent_pool))
    monkeypatch.setenv("QATLIB_LOCKED_PACKAGE_POOL_READ_ONLY", "1")
    assert not any(key.startswith("QATLIB_LOCKED_PACKAGE_POOL") for key in simulation._host_env(os.environ))
    monkeypatch.setattr(locked_package_pool, "locked_package_pool_path",
                        lambda *_: pytest.fail("simulation consulted the global package pool"))
    write(upstream, "Provider/Value.lean", "dirty, ignored\n")
    write(upstream, "Local.lean", "untracked, ignored\n")
    before = git(upstream, "status", "--porcelain")
    for call in ("_snapshot", "run_simulation"):
        monkeypatch.setattr(simulation, call, lambda *a: pytest.fail("dry run entered execution"))
    monkeypatch.setattr(workspace, "_pool_scope", lambda *a, **kw: pytest.fail("dry run acquired a lease"))
    monkeypatch.setattr(simulation.supervisor, "run", lambda *a, **kw: pytest.fail("dry run launched a child"))
    plan = promotion.plan_simulation(spec, context)
    code, report = invoke(sample, monkeypatch, capsys, "--dry-run", "--wait-admission", "2", "--allow-local-heavy")
    assert code == 0 and report["status"] == "planned"
    assert report["schema"] == "qatlib.promotion-simulation/v1"
    data = report["data"]
    assert data["plan_digest"] == plan.plan_digest
    assert data["upstream"]["input_commit"] == candidate
    assert data["run_id"] is None and data["writes"] == [] and data["planned_writes"]
    assert git(upstream, "status", "--porcelain") == before
    assert not Path(context.env["QATLIB_HOME"]).exists()
    assert not Path(context.env["XDG_STATE_HOME"]).exists()
    assert not parent_pool.exists()


@pytest.mark.parametrize("options", [["-C", "."], ["--profile", "ci"], ["a.lean"], ["--module", "A"],
                                      ["--full"], ["--lint"], ["--test"], ["--against", "Up"], ["--", "-Dfoo=true"]])
def test_simulation_modes_are_mutually_exclusive(sample, monkeypatch, capsys, options):
    code, _ = invoke(sample, monkeypatch, capsys, *options)
    assert code == 2


@pytest.mark.parametrize("field,value", [("schema", True), ("schema", 2), ("unknown", {}), ("verification", {}),
                                        ("upstream", {"mode": "candidate", "source": {"kind": "url"}})])
def test_invalid_plan_fields(sample, field, value):
    spec, context, *_ = sample
    spec[field] = value
    with pytest.raises(simulation.SimulationError) as exc:
        promotion.plan_simulation(spec, context)
    assert exc.value.code == 2


def test_duplicate_keys_and_path_traversal(sample, tmp_path):
    spec, context, *_ = sample
    path = tmp_path / "duplicate.json"
    path.write_text('{"schema": 1,"schema": 1}', encoding="utf-8")
    with pytest.raises(simulation.SimulationError, match="duplicate JSON key"):
        promotion.plan_simulation(path, context)
    spec["downstream"]["retire"][0]["path"] = "Consumer/../Consumer.lean"
    with pytest.raises(simulation.SimulationError, match="unsafe repository path"):
        promotion.plan_simulation(spec, context)


def test_snapshot_requires_complete_exact_inventory(sample):
    spec, context, upstream, *_ = sample
    snapshot = context.base_dir / "files"
    snapshot.mkdir()
    items = []
    for path in upstream.rglob("*"):
        rel = path.relative_to(upstream)
        if path.is_file() and ".git" not in rel.parts:
            write(snapshot, rel, path.read_bytes())
            items.append({"path": rel.as_posix(), "mode": "100644", "sha256": digest(path.read_bytes())})
    spec["upstream"]["source"] = {"kind": "snapshot", "dir": "files", "inventory": items}
    plan = promotion.plan_simulation(spec, context)
    assert plan.data["upstream"]["input_commit"] is None
    write(snapshot, "extra", "not inventoried")
    with pytest.raises(simulation.SimulationError, match="exact file set"):
        promotion.plan_simulation(spec, context)


def prepare_drift(sample):
    spec, context, upstream, downstream, old, _ = sample
    support = project(context.base_dir / "support", "Support", "module\n")
    first = commit(support)
    write(support, "Support.lean", "module\npublic def supported : Nat := 1\n")
    second = commit(support)
    support_pin = pin("Support", support, second)
    with (upstream / "lakefile.toml").open("ab") as stream:
        stream.write(f'\n[[require]]\nname = "Support"\ngit = "{support.as_posix()}"\nrev = "{second}"\n'.encode())
    write(upstream, "lake-manifest.json", manifest("Provider", [support_pin]))
    commit(upstream)
    original_pin = pin("Provider", upstream, old)
    write(downstream, "lake-manifest.json", manifest("Consumer", [original_pin, pin("Support", support, first, inherited=True)]))
    commit(downstream)
    reviewed = manifest("Consumer", [original_pin, {**support_pin, "inherited": True}])
    write(context.base_dir, "expected.json", reviewed)
    return second, {"path": "expected.json", "sha256": digest(reviewed), "allowed_package_changes": ["Support"]}


def test_pin_drift_fails_before_writes_then_accepts_reviewed_lock(sample, monkeypatch, capsys):
    spec, context, *_ = sample
    second, expected = prepare_drift(sample)
    code, report = invoke(sample, monkeypatch, capsys)
    assert code == 69
    assert report["diagnostics"][0]["category"] == "candidate_graph_unresolved"
    assert report["diagnostics"][0]["package"] == "Support"
    assert report["data"]["writes"] == [] and not Path(context.env["QATLIB_HOME"]).exists()
    spec["downstream"]["expected_lock"] = expected
    plan = promotion.plan_simulation(spec, context)
    assert plan.data["dependency"]["pin_changes"][0]["after"]["rev"] == second
    assert plan.downstream_packages["Support"].view.tree.commit == second


def overlay_spec(sample):
    spec, context, upstream, _, old, candidate = sample
    data = ("diff --git a/Provider.lean b/Provider.lean\n--- a/Provider.lean\n+++ b/Provider.lean\n"
            "@@ -1,2 +1,2 @@\n module\n-public def legacy : Nat := 1\n+public import Provider.Value\n")
    write(context.base_dir, "up.patch", data)
    spec["upstream"] = {"mode": "overlay", "source": {"kind": "git", "repo": upstream.name, "ref": old},
                        "overlay": {"closure_source": {"kind": "git", "repo": upstream.name, "ref": candidate},
                                    "files": [{"source_module": "Provider.Value", "source_path": "Provider/Value.lean",
                                               "source_sha256": digest(VALUE), "destination_module": "Provider.Value",
                                               "destination_path": "Provider/Value.lean", "expected_before_sha256": None,
                                               "expected_after_sha256": digest(VALUE)}],
                                    "patch": {"path": "up.patch", "sha256": digest(data)},
                                    "extra_paths": [{"path": "Provider.lean", "role": "aggregate entry",
                                                     "expected_before_sha256": digest(OLD),
                                                     "expected_after_sha256": digest("module\npublic import Provider.Value\n")}]}}


def test_overlay_freezes_reviewed_closure_and_patch(sample):
    spec, context, _, _, old, candidate = sample
    overlay_spec(sample)
    plan = promotion.plan_simulation(spec, context)
    assert plan.data["upstream"]["input_commit"] == old
    assert plan.data["overlay"]["closure_source"]["input_commit"] == candidate
    assert list(plan.upstream.view.edits) == ["Provider/Value.lean", "Provider.lean"]
    assert not Path(context.env["QATLIB_HOME"]).exists()
    failing = deepcopy(spec)
    failing["upstream"]["overlay"]["extra_paths"] = []
    with pytest.raises(simulation.SimulationError, match="outside the reviewed closure"):
        promotion.plan_simulation(failing, context)


@pytest.mark.parametrize("mode", ["candidate", "overlay"])
def test_tracked_symlinks_are_frozen_and_materialized(sample, monkeypatch, capsys, mode):
    spec, context, upstream, downstream, old, _ = sample
    if mode == "overlay":
        overlay_spec(sample)
        git(upstream, "checkout", "--detach", old)
    write(upstream, "docs/readme.md", "provider docs")
    upstream_links = {"README.md": "docs/../docs/readme.md"}
    rev = commit_symlinks(upstream, upstream_links, "docs/readme.md")
    if mode == "overlay":
        write(upstream, "Provider.lean", "module\npublic import Provider.Value\n")
        write(upstream, "Provider/Value.lean", VALUE)
        git(upstream, "add", "--", "Provider.lean", "Provider/Value.lean")
        git(upstream, "commit", "-qm", "fixture closure")
        spec["upstream"]["source"]["ref"] = rev
        spec["upstream"]["overlay"]["closure_source"]["ref"] = "HEAD"
    write(downstream, "guides/readme.md", "consumer docs")
    write(downstream, "pursuits/card.md", "question card")
    downstream_links = {".agents/skills": "../skills", "skills": "guides", "OPEN-QUESTIONS": "pursuits"}
    commit_symlinks(downstream, downstream_links, "guides/readme.md", "pursuits/card.md")
    write(downstream, "skills", "uncommitted placeholder bytes")

    plan = promotion.plan_simulation(spec, context)
    code, receipt = invoke(sample, monkeypatch, capsys, "--dry-run")
    assert code == 0 and receipt["status"] == "planned", receipt
    assert receipt["data"]["plan_digest"] == plan.plan_digest
    assert receipt["data"]["writes"] == []
    for side, links in (("upstream", upstream_links), ("downstream", downstream_links)):
        source = receipt["data"][side]
        inventory = {"git_tree": source["input_tree"], "symlinks": {
            path: ["120000", digest(target)] for path, target in links.items()}}
        assert source["inventory_digest"] == digest(json.dumps(inventory, sort_keys=True, separators=(",", ":")))
    if mode == "overlay":
        closure = receipt["data"]["overlay"]["closure_source"]
        assert closure["inventory_digest"] != closure["input_tree"]

    runner = simulation._Run(plan, context)
    runner.snapshot()
    if mode == "overlay":
        runner.overlay()
    runner.retire()
    runner.materialize_dependencies()
    runner.verify_final_sources()
    for rel, expected in (("upstream/README.md", "provider docs"),
                          ("downstream/.agents/skills/readme.md", "consumer docs"),
                          ("downstream/OPEN-QUESTIONS/card.md", "question card")):
        if not any(rel == link or rel.startswith(link + "/") for link in runner.data["skipped_nonbuild_symlinks"]):
            assert (runner.work / rel).read_text(encoding="utf-8") == expected
    assert (downstream / "skills").read_text(encoding="utf-8") == "uncommitted placeholder bytes"


@pytest.mark.parametrize("links, path, reason", [
    ({"skills": "/not-local"}, "skills", "absolute"),
    ({"skills": "C:outside"}, "skills", "drive-relative"),
    ({".agents/skills": "../../outside"}, ".agents/skills", "escapes the repository root"),
    ({"skills": ".git/config"}, "skills", "unsafe target component"),
    ({"docs/alias": "..", "skills": "docs/alias/.."}, "skills", "backtracks"),
    ({"lake-manifest.json": "docs/readme.md"}, "lake-manifest.json", "protected"),
    ({".lake": "docs"}, ".lake", "protected"),
    ({"docs/package-overrides.json": "readme.md"}, "docs/package-overrides.json", "protected"),
])
def test_unsafe_git_symlinks_fail_preflight(sample, monkeypatch, capsys, links, path, reason):
    _, context, _, downstream, *_ = sample
    commit_symlinks(downstream, links)
    code, receipt = invoke(sample, monkeypatch, capsys, "--dry-run")
    assert code == 1 and receipt["status"] == "failed"
    diagnostic, = receipt["diagnostics"]
    assert diagnostic["category"] == "source_mismatch" and diagnostic["path"] == path
    assert reason in diagnostic["detail"]
    assert receipt["data"]["writes"] == [] and not Path(context.env["QATLIB_HOME"]).exists()


def test_overlay_closure_rejects_unsafe_symlink(sample):
    spec, context, upstream, *_ = sample
    overlay_spec(sample)
    rev = commit_symlinks(upstream, {"docs/readme.md": "../../outside"})
    spec["upstream"]["overlay"]["closure_source"]["ref"] = rev
    with pytest.raises(simulation.SimulationError, match="docs/readme.md.*escapes the repository root"):
        promotion.plan_simulation(spec, context)


def test_probe_must_be_a_regular_git_file(sample):
    spec, context, _, downstream, *_ = sample
    write(downstream, "ActualProbe.lean", PROBE)
    commit_symlinks(downstream, {"Probe.lean": "ActualProbe.lean"}, "ActualProbe.lean")
    with pytest.raises(simulation.SimulationError, match="Probe.lean.*regular file is required"):
        promotion.plan_simulation(spec, context)


@pytest.mark.parametrize("build_path", [False, True])
def test_symlink_privilege_fallback_only_skips_nonbuild_paths(sample, monkeypatch, build_path):
    spec, context, _, downstream, *_ = sample
    link = "Consumer/alias" if build_path else ".agents/skills"
    write(downstream, "guides/readme.md", "consumer docs")
    commit_symlinks(downstream, {link: "../guides"}, "guides/readme.md")

    def privilege_unavailable(self, target, *, target_is_directory):
        assert target == os.path.join("..", "guides") and target_is_directory
        error = OSError("A required privilege is not held by the client")
        error.winerror = 1314
        raise error

    monkeypatch.setattr(Path, "symlink_to", privilege_unavailable)
    runner = simulation._Run(promotion.plan_simulation(spec, context), context)
    if build_path:
        with pytest.raises(simulation.SimulationError, match="could not materialize Git symlink 'Consumer/alias'"):
            runner.snapshot()
        assert runner.data["skipped_nonbuild_symlinks"] == []
    else:
        runner.snapshot()
        runner.retire()
        runner.materialize_dependencies()
        runner.verify_final_sources()
        assert runner.data["skipped_nonbuild_symlinks"] == ["downstream/.agents/skills"]
        write(runner.roots["downstream"], link, "unexpected replacement")
        with pytest.raises(simulation.SimulationError, match="source changed during execution: .agents/skills"):
            runner.verify_final_sources()


def test_retirement_mismatch_is_preflight_and_residues_preserve_diagnostics(sample):
    spec, context, upstream, downstream, _, _ = sample
    before = (downstream / "lake-manifest.json").read_bytes()
    wrong = deepcopy(spec)
    wrong["downstream"]["retire"][0]["sha256"] = "0" * 64
    with pytest.raises(simulation.SimulationError, match="missing or changed"):
        promotion.plan_simulation(wrong, context)
    write(downstream, "Consumer.lean", "module\npublic import Consumer.Old\n")
    commit(downstream)
    plan = promotion.plan_simulation(spec, context)
    receipt = promotion.run_simulation(plan, context)
    data = receipt["data"]
    assert receipt["exit_code"] == 1 and receipt["diagnostics"][0]["category"] == "retirement_residue", receipt
    assert data["stages"][2]["id"] == "retire" and data["stages"][2]["status"] == "failed"
    run = Path(data["run_root"])
    assert (run / "work/retired/Consumer/Old.lean").read_bytes().decode() == OLD
    assert json.loads((run / "receipt.json").read_bytes()) == receipt
    assert (downstream / "Consumer/Old.lean").is_file()
    assert (downstream / "lake-manifest.json").read_bytes() == before
    assert git(upstream, "status", "--porcelain") == ""
    assert not (run / "work/upstream/.git/objects/info/alternates").exists()


def test_hard_isolation_request_fails_before_writes(sample):
    spec, context, *_ = sample
    context = replace(context, require_process_isolation=True)
    receipt = promotion.run_simulation(promotion.plan_simulation(spec, context), context)
    assert receipt["diagnostics"][0]["category"] == "isolation_unavailable"
    assert receipt["data"]["writes"] == []


def test_run_rechecks_state_path_after_planning(sample):
    spec, context, upstream, *_ = sample
    plan = promotion.plan_simulation(spec, context)
    try:
        Path(context.env["QATLIB_HOME"]).symlink_to(upstream, target_is_directory=True)
    except OSError:
        pytest.skip("creating a symlink is unavailable")
    receipt = promotion.run_simulation(plan, context)
    assert receipt["diagnostics"][0]["category"] == "isolation_unavailable"
    assert receipt["data"]["writes"] == []
    assert not (upstream / "state").exists()


def test_downstream_patch_is_frozen_and_applied_only_in_the_run(sample):
    spec, context, _, downstream, *_ = sample
    data = ("diff --git a/Probe.lean b/Probe.lean\n--- a/Probe.lean\n+++ b/Probe.lean\n"
            "@@ -1,3 +1,3 @@\n module\n import Provider\n-example : candidateValue = 7 := rfl\n"
            "+example : candidateValue = 7 := by rfl\n")
    write(context.base_dir, "consumer.patch", data)
    spec["downstream"]["patch"] = {"path": "consumer.patch", "sha256": digest(data), "paths": ["Probe.lean"]}
    plan = promotion.plan_simulation(spec, context)
    assert plan.data["downstream_patch_paths"] == ["Probe.lean"]
    runner = simulation._Run(plan, context)
    runner.snapshot()
    runner.retire()
    assert (runner.roots["downstream"] / "Probe.lean").read_bytes().endswith(b":= by rfl\n")
    assert (downstream / "Probe.lean").read_bytes() == PROBE.encode()


def test_interface_rejects_a_proof_using_another_provider(sample, monkeypatch):
    spec, context, _, downstream, *_ = sample
    plan = promotion.plan_simulation(spec, context)
    runner = simulation._Run(plan, context)
    runner.snapshot()
    original_provider = downstream / "wrong/Provider.olean"
    write(downstream, "wrong/Provider.olean", "wrong source")

    def setup(side, action, path, *, no_build):
        assert (side, action, path, no_build) == ("downstream", "setup-file", "Probe.lean", True)
        return json.dumps({"importArts": {"Provider": [[str(original_provider)], []]}}).encode()

    monkeypatch.setattr(runner, "lake", setup)
    with pytest.raises(simulation.SimulationError, match="wrong .olean provider") as exc:
        runner.interface()
    assert exc.value.category == "provider_not_proven"


def test_nested_audit_driver_keeps_reviewed_arguments(sample, monkeypatch):
    spec, context, _, _, *_ = sample
    spec["verification"]["axiom_audit"] = {"package_side": "downstream", "driver": "test", "targets": ["Consumer"]}
    runner = simulation._Run(promotion.plan_simulation(spec, context), context)
    calls = []
    monkeypatch.setattr(runner, "verify_graph", lambda side: calls.append((side, "verify_graph")))
    monkeypatch.setattr(runner, "lake", lambda *args: calls.append(args))
    assert runner.gates("axiom_audit")[0]["status"] == "passed"
    assert calls == [("downstream", "verify_graph"), ("downstream", "test", "--", "Consumer")]


@pytest.mark.parametrize("mode", ["candidate", "overlay", "reviewed_lock"])
def test_native_lake_proves_candidate_and_keeps_real_repos_untouched(sample, monkeypatch, mode):
    from qatlib.env import trash

    spec, context, upstream, downstream, _, _ = sample
    try:
        toolchain.resolve_installed_toolchain(upstream, context.env)
    except toolchain.ToolchainMissing:
        pytest.skip("installed Lean 4.35.0 is required for native Lake integration")
    support = None
    if mode == "overlay":
        overlay_spec(sample)
    if mode == "reviewed_lock":
        support, expected = prepare_drift(sample)
        spec["downstream"]["expected_lock"] = expected
    # The test uses its own pool location. Keep platform resource controllers
    # and host Trash out of the fixture where the Trash location is implicit.
    if mode != "candidate":
        monkeypatch.setattr(workspace, "_pool_scope", lambda *a, **kw: nullcontext(None))
    monkeypatch.setattr(workspace, "_backend_command", lambda argv, *a, **kw: argv)
    native_trash = mode == "candidate" and sys.platform.startswith("linux")
    native_recycle = trash.trash
    cleaned = []

    def verify_and_recycle(work, env):
        # Assert the contents while their paths are known. Native Trash can
        # use the source volume's own bin and can rename the recycled item.
        override = work / "downstream/.lake/package-overrides.json"
        entries = json.loads(override.read_bytes())["packages"]
        assert entries[0] == {"name": "Provider", "dir": "../upstream", "type": "path", "copy": False,
                              "scope": "", "inherited": False, "configFile": "lakefile.toml", "manifestFile": "lake-manifest.json"}
        assert len(entries) == (2 if support else 1)
        if support:
            assert entries[1]["name"] == "Support" and entries[1]["rev"] == support
            assert git(override.parent / "packages/Support", "rev-parse", "HEAD") == support
        assert not (override.parent / "packages/Provider").exists()
        if native_trash:
            assert env == {"XDG_DATA_HOME": str(work.parent / "recycle")}
            native_recycle(work, env)
        else:
            work.rename(work.parent / "recycled-fixture")
        cleaned.append(work)

    monkeypatch.setattr(trash, "trash", verify_and_recycle)
    locks = {path: (path / "lake-manifest.json").read_bytes() for path in (upstream, downstream)}
    heads = {path: git(path, "rev-parse", "HEAD") for path in (upstream, downstream)}
    indexes = {path: (path / ".git/index").read_bytes() for path in (upstream, downstream)}
    plan = promotion.plan_simulation(spec, context)
    receipt = promotion.run_simulation(plan, context)
    data = receipt["data"]
    assert receipt["status"] == "passed", (receipt["diagnostics"], data["stages"])
    assert all(stage["status"] == "passed" for stage in data["stages"])
    run = Path(data["run_root"])
    assert cleaned == [run / "work"]
    assert data["dependency"]["verified"]
    assert data["cleanup"]["status"] == "recycled"
    assert not (run / "work").exists()
    assert Path(data["dependency"]["resolved_provider"]["probes"][0]["modules"]["Provider"]["olean"]) == (
        run / "work/upstream/.lake/build/lib/lean/Provider.olean")
    for path in (upstream, downstream):
        assert (path / "lake-manifest.json").read_bytes() == locks[path]
        assert (path / ".git/index").read_bytes() == indexes[path]
        assert git(path, "rev-parse", "HEAD") == heads[path]
        assert not (path / ".lake").exists()
