"""Local cache admission uses the complete library inventory, not a single archive."""
import json
from unittest.mock import patch

import pytest

from qatlib.env import artifact_state as state, native_revision
from qatlib.project import git_identity


@pytest.fixture
def sample(tmp_path):
    cache = tmp_path / "cache"
    root = tmp_path / "project"
    package = "Example"
    source = root / ".lake/packages" / package
    tree = source / "src/Example"
    tree.mkdir(parents=True)
    for name in ("One", "Two"):
        (tree / (name + ".lean")).write_text(f"def item{name} := 1\n")
    (source / "lakefile.toml").write_text('name="Example"\n[[lean_lib]]\nname="Example"\nsrcDir="src"\n')
    toolchain = "leanprover/lean4:v4.35.0"
    revision = "a" * 40
    (root / "lean-toolchain").write_text(toolchain)
    (root / "lake-manifest.json").write_text(json.dumps({"packages": [{"name": package, "rev": revision}]}))
    manifests = cache / "revisions" / package
    outputs = cache / "outputs" / package
    for d in (cache / "artifacts", outputs, manifests):
        d.mkdir(parents=True)
    rows = []
    for index in range(2):
        key = f"{index+1:016x}"
        archive = f"{index+4:016x}.ltar"
        rows.append([key, archive])
        (cache / "artifacts" / archive).write_bytes(b"fixture")
        (outputs / (key + ".json")).write_text(json.dumps({"data": archive}))
    env = {"LAKE_CACHE_DIR": str(cache), "ELAN_HOME": str(tmp_path / "elan"), "ELAN_TOOLCHAIN": toolchain}
    manifest = manifests / (revision + ".jsonl")
    with patch.object(git_identity, "assert_clean_git_sources"):
        yield root, source, env, cache, package, revision, toolchain, manifest, outputs, rows


def write_manifest(path, rows):
    path.write_text('"2026-03-17"\n' + "".join(json.dumps(row) + "\n" for row in rows))


@pytest.mark.parametrize("where", ["restored", "revision"])
def test_one_mapping_never_marks_two_modules_warm(sample, where):
    root, source, env, cache, name, revision, _, manifest, outputs, rows = sample
    if where == "restored":
        manifest = state.restored_revision_manifest(root, name, revision, cache)
    write_manifest(manifest, rows[:1])
    assert state.complete_manifest(manifest, cache)
    assert not state.package_cache_warm(root, source, env)
    write_manifest(manifest, [rows[0], rows[0]])
    assert not state.package_cache_warm(root, source, env)
    write_manifest(manifest, rows)
    assert state.package_cache_warm(root, source, env)
    (outputs / (rows[0][0] + ".json")).write_text('{"data":"ffffffffffffffff.ltar"}')
    assert not state.package_cache_warm(root, source, env)


@pytest.mark.parametrize("style", ["string", "l", "ltar"])
def test_verified_old_receipt_is_read_only_and_complete(sample, style):
    root, source, env, cache, package, revision, tc, manifest, outputs, rows = sample
    old = manifest.with_suffix(".old")
    write_manifest(old, rows)
    assert native_revision.record(cache, package, revision, tc, old)
    archive = rows[0][1]
    mapping = outputs / (rows[0][0] + ".json")
    mapping.write_text(json.dumps({"data": archive if style == "string" else {style: archive}}))
    assert state.package_cache_warm(root, source, env)
    (root / "lean-toolchain").write_text("another-toolchain")
    assert not state.package_cache_warm(root, source, env)
    (root / "lean-toolchain").write_text(tc)
    mapping.write_text(json.dumps({"data": {"l": archive, "ltar": "ffffffffffffffff.ltar"}}))
    assert not state.package_cache_warm(root, source, env)
    mapping.write_text(json.dumps({"data": archive}))
    (cache / "artifacts" / archive).write_bytes(b"")
    assert not state.package_cache_warm(root, source, env)


def test_aggregate_globs_and_optional_libraries(sample):
    root, source, env, _, _, _, _, manifest, _, rows = sample
    write_manifest(manifest, rows)
    assert state.native_module_count(source) == 2
    (source / "src/Example.lean").write_text("import Example.One\n")
    assert state.native_module_count(source) == 3
    (source / "lakefile.toml").write_text(
        'name="Example"\ndefaultTargets=["Example"]\n[[lean_lib]]\nname="Example"\nsrcDir="src"\n'
        'globs=["Example", "Example.*", "Example.+"]\n[[lean_lib]]\nname="Optional"\n')
    (source / "Optional.lean").write_text("def another := 1\n")
    assert state.native_module_count(source) == 4
    assert not state.package_cache_warm(root, source, env)
