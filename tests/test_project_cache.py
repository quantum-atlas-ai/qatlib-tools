"""Consumer input coverage, signed native mappings and fail-closed cache restoration."""
from contextlib import nullcontext
from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from qatlib.env import prepare, project_inputs, r2_cache, signed_selection as seal, workspace
from qatlib.env.admission import CacheError
from qatlib.env.focused_cache import OFFICIAL
from tests._git_fixture import snapshot
from tests.test_focused_cache import call, project, trace


@pytest.fixture
def downstream(project):
    subprocess.run(["git", "init", "-q"], cwd=project, check=True)
    (project / ".gitignore").write_text(".lake/\nignored/\n")
    (project / "Example.lean").write_text("module\npublic import Qatlib.A\n")
    for directory, body in [
        ("Example", "import Qatlib.C\n"),
        ("examples", "meta import Qatlib.FromExample\n"),
        ("test", "import all Qatlib.FromTest\n"),
        ("scripts", "/- import Qatlib.Fake -/\nimport Mathlib.Logic.Basic\nimport Qatlib.FromScript\n"),
    ]:
        (project / directory).mkdir()
        (project / directory / "Extra.lean").write_text(body)
    snapshot(project)
    (project / "probe.py").write_text('PROBE_SOURCE: str = "module\\nimport Qatlib.B\\n"\n')
    return project


def test_combined_inputs_include_untracked_consumers_and_all_roots(downstream):
    inputs = project_inputs.discover(downstream)
    assert len(inputs.files) == 5 and "Example.lean" in inputs.files
    assert inputs.modules == ("Qatlib.A", "Qatlib.B", "Qatlib.C", "Qatlib.FromExample",
                              "Qatlib.FromScript", "Qatlib.FromTest")
    assert inputs.embedded == ("probe.py:1",)
    assert inputs.mathlib == ("Mathlib.Logic.Basic",)
    (downstream / "scripts/Extra.lean").write_text("import Qatlib.New\n")
    assert project_inputs.discover(downstream).digest != inputs.digest


@pytest.mark.parametrize("name,content", [
    ("probe.py", 'PROBE_SOURCE = make_source()\n'),
    ("probe.py", 'def generate():\n    LEAN_SOURCE = f"import Qatlib.{name}"\n'),
    ("probe.py", 'if ???'),
    ("bad.lean", 'import Qatlib.\n'),
    ("bad.lean", 'import Qatlib\n'),
    ("bad.lean", 'import Mathlib\n'),
    ("ignored/x.lean", 'import Qatlib.B\n'),
])
def test_unsupported_inputs_are_not_silently_ignored(downstream, name, content):
    path = downstream / name
    path.parent.mkdir(exist_ok=True)
    path.write_text(content)
    with pytest.raises(CacheError):
        project_inputs.discover(downstream)


@pytest.fixture
def evidence(project, tmp_path, monkeypatch):
    """Use tiny Git and native Lake objects. Replace only the cryptographic and compiler boundaries."""
    subprocess.run(["git", "init", "-q"], cwd=project, check=True)
    (project / ".gitignore").write_text(".lake/\n")
    (project / "Example.lean").write_text("import Qatlib.A\n")
    (project / "probe.py").write_text('PROBE_SOURCE = "import Qatlib.B\\n"\n')
    root = project / ".lake/packages/Qatlib"
    lock = project / "lake-manifest.json"
    package, math = json.loads(lock.read_bytes())["packages"]
    (root / "lake-manifest.json").write_text(json.dumps({"packages": [math]}))
    for driver in seal._DRIVERS:
        file = root / driver
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("fixture\n")
    revision = snapshot(root)
    package.update(rev=revision, inputRev=revision, inherited=False)
    lock.write_text(json.dumps({"packages": [package, dict(math, inherited=True)]}))
    with (project / "lakefile.toml").open("a") as file:
        file.write(f'[[require]]\nname="Qatlib"\ngit="{OFFICIAL}"\nrev="{revision}"\n')
    sha = seal._hash
    git = lambda *args: project_inputs._git(root, *args)
    inventory = seal._inventory(root, revision)
    outputs = {ext: sha(b"test output") for ext in [".olean", ".olean.server", ".olean.private"]}
    lines = ['"2026-03-17"']
    archives, rows = {}, []
    for i, source in enumerate(inventory):
        data = source["module"].encode()
        name = r2_cache._lake_byte_hash(data) + ".ltar"
        archives[name] = data
        key = f"{i + 1:016x}"
        lines.append(json.dumps([key, name]))
        rows.append(dict(source, dep_hash=key, archive=name, archive_sha256=sha(data),
                         source_sha256=sha((root / source["path"]).read_bytes()), compiled=outputs.copy()))
    raw = ("\n".join(lines) + "\n").encode()
    manifest = tmp_path / "mapping"
    manifest.write_bytes(raw)
    source = dict(tree=git("rev-parse", "HEAD^{tree}").decode().strip(),
                  input_tree=sha(git("rev-parse", *("HEAD:" + p for p in seal._INPUTS)).replace(b"\r\n", b"\n")),
                  modules=inventory, module_inventory_sha256=seal._canonical(inventory),
                  toolchain=(root / "lean-toolchain").read_text().strip(),
                  lock_sha256=sha((root / "lake-manifest.json").read_bytes()),
                  driver_sha256={p: sha(git("show", "HEAD:" + p)) for p in seal._DRIVERS},
                  axiom_allowlist=["Classical.choice", "Quot.sound", "propext"])
    producer = "quantum-atlas-ai/qatlib-staging"
    payload = dict(schema="qatlib.verification-receipt.v1", source=source, platform={"compiler": "fixture"},
                   producer=dict(repo=producer, ref="refs/heads/main", run="1", run_attempt="1", commit="f" * 40,
                                 workflow_ref=producer + "/.github/workflows/build.yml@refs/heads/main"),
                   gate_logs={gate: sha(b"log") for gate in seal._GATES},
                   gate_status={gate: "success" for gate in seal._GATES}, outputs_sha256=sha(raw),
                   audit=dict(modules=len(rows), declarations=5, public=2, private=3, log_sha256=sha(b"log")),
                   module_evidence=rows, module_evidence_sha256=seal._canonical(rows))
    def selected(*args):
        return seal._validate(payload, root, revision, {"compiler": "fixture"}, args[3], sha(b"receipt"))
    monkeypatch.setattr(seal, "verified_selection", selected)
    args = ["--project-inputs", "--trusted-key", str(tmp_path / "key"),
            "--receipt", "checked.json", "--signature", "checked.sig"]
    return SimpleNamespace(root=root, payload=payload, mapping=manifest, archives=archives, args=args,
                           selection=selected(None, None, None, {"Qatlib.A", "Qatlib.B", "Qatlib.C"}))


def test_offline_plan_is_partial_and_uses_the_whole_mapping(project, evidence, trace, capsys):
    args = [*evidence.args, "--plan-from", str(evidence.mapping)]
    rc, data = call(project, capsys, *args)
    assert rc == 0 and data["status"] == "planned", data
    assert data["modules"] == ["Qatlib.A", "Qatlib.B"]
    assert data["selected_modules"] == ["Qatlib.A", "Qatlib.B", "Qatlib.C"]
    assert data["mapping_rows"] == 4 and data["selected_archives"] == 3
    assert data["complete_revision"] is False
    evidence.mapping.write_bytes(evidence.mapping.read_bytes()[:-1])
    assert call(project, capsys, *args)[0] == 69
    assert trace == ([], [])


@pytest.mark.parametrize("bad", ["signature", "layer", "tree", "producer", "platform", "lock",
                                 "missing", "duplicate", "audit", "gate", "source", "upstream"])
def test_corrupt_identity_stops_before_transport(project, evidence, trace, capsys, bad, monkeypatch):
    payload = evidence.payload
    rows = payload["module_evidence"]
    if bad == "signature":
        monkeypatch.setattr(seal, "verified_selection", Mock(side_effect=CacheError("bad signature")))
    elif bad == "layer":
        rows[-1]["module"] = "Qatlib.Other"
    elif bad == "tree":
        payload["source"]["tree"] = "e" * 40
    elif bad == "producer":
        payload["producer"]["repo"] = "example/fork"
    elif bad == "platform":
        payload["platform"] = {}
    elif bad == "lock":
        payload["source"]["lock_sha256"] = "0" * 64
    elif bad == "missing":
        del rows[-1]["compiled"][".olean.private"]
    elif bad == "duplicate":
        rows[-1]["dep_hash"] = rows[0]["dep_hash"]
    elif bad == "audit":
        payload["audit"]["public"] = 1
    elif bad == "gate":
        payload["gate_status"]["lint"] = "skipped"
    elif bad == "source":
        rows[-1]["source_sha256"] = "0" * 64
    elif bad == "upstream":
        lock = project / "lake-manifest.json"
        data = json.loads(lock.read_bytes())
        data["packages"][1]["url"] = "https://example.invalid/other"
        lock.write_text(json.dumps(data))
    payload["module_evidence_sha256"] = seal._canonical(rows)
    rc, doc = call(project, capsys, *evidence.args)
    assert rc == 69 and trace == ([], []), doc


def test_untrusted_or_unverifiable_key_is_not_accepted(tmp_path, monkeypatch):
    repo = tmp_path / "project"
    repo.mkdir()
    key, receipt, signature = (tmp_path / suffix for suffix in ("key", "receipt", "signature"))
    key.write_bytes(b"key")
    receipt.write_bytes(b"evidence")
    signature.write_bytes(b"x" * 64)
    with pytest.raises(CacheError, match="outside"):
        seal.verified_bytes(repo, receipt, signature, repo / "key")
    monkeypatch.setattr(seal.subprocess, "check_output", lambda *a, **kw: bytes.fromhex("302a300506032b6570032100") + bytes(32))
    monkeypatch.setattr(seal.subprocess, "run", Mock(side_effect=subprocess.CalledProcessError(1, "openssl")))
    with pytest.raises(CacheError, match="cannot verify"):
        seal.verified_bytes(repo, receipt, signature, key)


def test_no_partial_mapping_or_forged_full_revision(project, evidence):
    raw = evidence.mapping.read_bytes()
    lines = raw.splitlines()
    for bad in [b"\n".join(lines[:-1]), raw + lines[-1], raw.replace(b"0000000000000001", b"1000000000000001")]:
        with pytest.raises(CacheError):
            replace(evidence.selection, mapping_sha256=seal._hash(bad)).check_mapping(bad)
    with pytest.raises(CacheError, match="complete repository"):
        prepare.restore_repository(project, evidence.root, {}, signed_selection=evidence.selection)


def test_signed_transfer_checks_native_and_strong_hashes_before_install(project, evidence, tmp_path):
    cache = tmp_path / "local"
    cache.mkdir()
    first = min(evidence.selection.archives)
    def get(archives, raw):
        def fetch(downloads, *_):
            assert list(downloads) == [first[:-5]]
            downloads[first[:-5]].write_bytes(raw)
        r2_cache.restore_artifacts(project, evidence.mapping, {"artifactEndpoint": "https://example.invalid"},
                                   "scope", {"LAKE_CACHE_DIR": str(cache)}, "Qatlib",
                                   fetch=fetch, measure=lambda *a, **kw: nullcontext(), signed_archives=archives)
    for subset, data in [({}, b""), ({"f" * 16 + ".ltar": "1" * 64}, b""),
                         ({first: "0" * 64}, evidence.archives[first]),
                         ({first: evidence.selection.archives[first]}, b"wrong")]:
        with pytest.raises(CacheError):
            get(subset, data)
        assert not (cache / "artifacts" / first).exists()


def test_real_cli_restores_only_verified_subset_and_rechecks_warm_output(project, evidence, trace, capsys, monkeypatch):
    calls = []
    def download(downloads, *_):
        for key, dest in downloads.items():
            name = key + ".ltar"
            calls.append(name)
            dest.write_bytes(evidence.archives[name])
    def manifest(url, dest, *_):
        dest.write_bytes(evidence.mapping.read_bytes())
        return "200"
    child = workspace._managed_child
    library = evidence.root / ".lake/build/lib/lean/Qatlib"
    def restore(cmd, **kwargs):
        result = child(cmd, **kwargs)
        if cmd[:3] == ["lake", "cache", "add"]:
            staged = Path(kwargs["env"]["LAKE_CACHE_DIR"]) / "outputs/Qatlib"
            (staged / "123456789abcdef0.json").unlink()
            for key, archive in evidence.selection.mappings.items():
                (staged / (key + ".json")).write_text(json.dumps(
                    {"schemaVersion": "2026-02-25", "data": archive}))
        if cmd[:3] == ["lake", "--no-build", "build"]:
            assert kwargs["env"]["LAKE_NO_CACHE"] == "true"
            assert Path(kwargs["env"]["LAKE_CONFIG"]).read_text().strip() == "[cache]"
            for name in "ABC":
                (library / (name + ".olean.private")).write_bytes(b"test output")
        return result
    monkeypatch.setattr(prepare, "_fetch", manifest)
    monkeypatch.setattr(prepare, "_fetch_artifacts", download)
    monkeypatch.setattr(workspace, "_managed_child", restore)
    rc, data = call(project, capsys, *evidence.args)
    assert rc == 0 and data["complete_revision"] is False, data
    assert sorted(calls) == sorted(evidence.selection.archives)
    assert trace[1][-1] == ["lake", "--no-build", "build", "Qatlib/+Qatlib.A", "Qatlib/+Qatlib.B"]
    assert not list((project / ".lake").glob("qatlas-*.json*"))
    assert not (Path(os.environ["LAKE_CACHE_DIR"]) / "qatlib-verified-revisions").exists()
    calls.clear()
    assert call(project, capsys, *evidence.args)[1]["mapping"] == "verified-local"
    (library / "C.olean.private").write_bytes(b"forged")
    assert call(project, capsys, *evidence.args)[0] == 69
    assert not calls


def test_partial_native_registration_is_not_published(tmp_path):
    staged, cache = tmp_path / "staged", tmp_path / "empty"
    cache.mkdir()
    path = staged / "outputs/Qatlib"
    path.mkdir(parents=True)
    (path / "0123456789abcdef.json").write_text(json.dumps(
        {"schemaVersion": "2026-02-25", "data": "deadbeef00000000.ltar"}))
    with pytest.raises(CacheError, match="signed Qatlib mapping"):
        prepare._publish_native_mappings(staged, cache, expected={"0123456789abcdef": "0123456789abcdef.ltar"})
    assert not (cache / "outputs").exists()


def test_reject_logically_incompatible_flags(project, capsys, trace):
    for args in [["--project-inputs"], ["--receipt", "a", "Qatlib.A"], ["--plan-from", "map"],
                 ["--project-inputs", "--receipt", "a", "--signature", "s", "--trusted-key", "key", "Qatlib.A"]]:
        assert call(project, capsys, *args)[0] == 2
    assert trace == ([], [])


def test_plan_rechecks_inputs_after_authentication(project, evidence, trace, capsys, monkeypatch):
    validate = seal.verified_selection
    def replace_inputs(*args):
        selected = validate(*args)
        (project / "probe.py").write_text('PROBE_SOURCE = "import Qatlib.C"')
        return selected
    monkeypatch.setattr(seal, "verified_selection", replace_inputs)
    rc, data = call(project, capsys, *evidence.args, "--plan-from", str(evidence.mapping))
    assert rc == 69 and "consumer inputs changed" in data["detail"]
    assert trace == ([], [])
