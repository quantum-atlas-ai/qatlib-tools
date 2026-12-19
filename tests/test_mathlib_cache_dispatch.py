"""The pinned Mathlib client has a narrower scope than a root cache wrapper."""
import json
from pathlib import Path
from unittest.mock import Mock

import pytest
from qatlib.env import artifact_state, budget, prepare


def project(path: Path):
    manifest = {"packages": [
        {"name": "mathlib", "type": "git", "rev": "a"*40,
         "url": "https://github.com/leanprover-community/mathlib4.git"},
    ]}
    (path / "lake-manifest.json").write_text(json.dumps(manifest))
    (path / "lakefile.toml").write_text(
        'name = "Qatlib"\n[[lean_exe]]\nname = "cache"\nroot = "QatlibCache"\n')
    return path


def test_qualified_client_under_a_project_with_its_own_cache(tmp_path):
    root = project(tmp_path)
    qualified = ["lake", "exe", "mathlib/cache", "get", "Mathlib.Init"]
    assert budget.mathlib_cache_get(qualified, root)
    assert budget.command_request(qualified, root) == (True, [], False)
    assert not budget.mathlib_cache_get(["lake", "exe", "cache", *qualified[3:]], root)
    assert not budget.mathlib_cache_get(qualified[:-1], root)
    for suffix in ("Other.Init", "--untrusted", "Mathlib.A/B"):
        assert not budget.mathlib_cache_get([*qualified, suffix], root)
    (root / ".lake").mkdir()
    (root / ".lake/package-overrides.json").write_text("{}")
    assert not budget.mathlib_cache_get(qualified, root)


def test_no_explicit_mathlib_lock(tmp_path):
    project(tmp_path)
    (tmp_path / "lake-manifest.json").write_text('{"packages":[]}')
    assert not budget.mathlib_cache_get(["lake", "exe", "mathlib/cache", "get", "Mathlib.Init"], tmp_path)


def test_dynamic_lake_file_does_not_prove_the_unqualified_client_is_mathlib(tmp_path):
    project(tmp_path)
    (tmp_path / "lakefile.toml").unlink()
    (tmp_path / "lakefile.lean").write_text("import Lake\nopen Lake DSL\npackage Example\nlean_exe cache\n")
    assert not budget.mathlib_cache_get(["lake", "exe", "cache", "get", "Mathlib.Init"], tmp_path)


@pytest.mark.parametrize("hook,warm,binary,expected", [
    (True, True, False, "deferred-bootstrap"),
    (False, False, False, "mathlib"),
    (False, True, False, "mathlib"),
    (False, True, True, "mathlib"),
])
def test_bootstrap_missing_even_if_build_directory_survived(
    tmp_path, monkeypatch, hook, warm, binary, expected
):
    root = project(tmp_path)
    math = root / ".lake/packages/mathlib"
    bindir = math / ".lake/build/bin"
    bindir.mkdir(parents=True)
    if binary:
        (bindir / ("cache.exe" if prepare.sys.platform == "win32" else "cache")).write_bytes(b"client")
    cache = root / "native-cache"
    cache.mkdir()
    env = {"QATLIB_SKIP_ROOT_CACHE": "1", "LAKE_CACHE_DIR": str(cache)}
    child = Mock()
    monkeypatch.setattr(artifact_state, "package_cache_warm", lambda *_: False)
    monkeypatch.setattr(prepare, "_cache_run", child)
    result = prepare._restore_native_package(
        root, math, cache, env, "mathlib", {}, None, hook=hook, warm_mathlib=warm
    )
    assert result == expected
    if hook or (warm and binary):
        child.assert_not_called()
    else:
        child.assert_called_once_with(["lake", "exe", "mathlib/cache", "get"], root, env)
