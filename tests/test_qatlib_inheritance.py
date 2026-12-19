import json
import subprocess

import pytest

from qatlib_env.config import load_config
from qatlib_env.project import lake_config
from tests._git_fixture import snapshot


def _dependency(project, name, config):
    root = project / ".lake/packages" / name
    root.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / "export.toml").write_text(config, encoding="utf-8")
    return {"name": name, "type": "git", "rev": snapshot(root),
            "url": f"https://github.com/example/{name}"}


@pytest.fixture
def hierarchy(tmp_path):
    first = _dependency(tmp_path, "First", 'schema=1\nextends=["repo:Second#export.toml"]\n'
                        '[profiles.ci]\nbuild_targets=["Consumer"]\n')
    second = _dependency(tmp_path, "Second", 'schema=1\nextends=["builtin:qatlib"]\n'
                         '[packages.Base]\ncache_scope="example/base"\n'
                         '[profiles.ci]\nlean_threads=2\n')
    (tmp_path / "lake-manifest.json").write_text(json.dumps({"packages": [first, second]}))
    (tmp_path / "qatlib.toml").write_text('schema=1\nextends=["repo:First#export.toml"]\n'
                                         '[project]\npackage="Consumer"\nsource_roots=["Consumer"]\n'
                                         'targets=["Consumer"]\n')
    (tmp_path / "lakefile.lean").write_text('THIS FILE MUST NOT EXECUTE\n')
    env = {"HOME": str(tmp_path / "home"), "QATLIB_PROFILE": "ci"}
    return tmp_path, second, env


def test_confirms_n_layers_and_pinned_blob_provenance(hierarchy):
    project, pin, env = hierarchy
    upstream = project / ".lake/packages/Second/export.toml"
    upstream.write_text('schema=1\n[profiles.ci]\nlean_threads=99\n')
    config = load_config(project, env)
    assert config.profile["build_targets"] == ["Consumer"] and config.profile["lean_threads"] == 2
    assert config.inheritance["profiles.edit.jobs"] == "builtin:qatlib@1"
    assert config.inheritance["packages.Base.cache_scope"] == f"repo:Second@{pin['rev']}#export.toml"
    assert lake_config(project)["defaultTargets"] == ["Consumer"]


@pytest.mark.parametrize("mode", ["cycle", "escape", "limits", "credential", "conflict", "mismatch"])
def test_invalid_inheritance_is_rejected(hierarchy, mode):
    project, pin, env = hierarchy
    path = project / "qatlib.toml"
    first = project / ".lake/packages/First"
    second = project / ".lake/packages/Second"
    match = mode
    if mode == "escape":
        path.write_text('schema=1\nextends=["repo:First#../export.toml"]\n')
        match = "leaves"
    elif mode == "conflict":
        (first / "export.toml").write_text('schema=1\n[packages.Base]\ncache_scope="other/base"\n')
        path.write_text('schema=1\nextends=["repo:First#export.toml", "repo:Second#export.toml"]\n')
        lock = json.loads((project / "lake-manifest.json").read_text())
        lock["packages"][0]["rev"] = snapshot(first)
        (project / "lake-manifest.json").write_text(json.dumps(lock))
    else:
        raw = {
            "cycle": 'extends=["repo:First#export.toml"]\n',
            "limits": '[profiles.ci]\nlocal_pool_mib=65536\n',
            "credential": '[packages.Base]\nrevision_endpoint="https://user:' + 'password@cache.example.test"\n',
            "mismatch": "",
        }[mode]
        (second / "export.toml").write_text("schema=1\n" + raw)
        new_pin = snapshot(second)
        match = {"limits": "invalid profiles", "mismatch": "differs from locked revision"}.get(mode, mode)
        if mode != "mismatch":
            lock = json.loads((project / "lake-manifest.json").read_text())
            lock["packages"][1]["rev"] = new_pin
            (project / "lake-manifest.json").write_text(json.dumps(lock))
    with pytest.raises(ValueError, match=match):
        load_config(project, env)
    if mode == "conflict":
        with path.open("a") as stream:
            stream.write('[packages.Base]\ncache_scope="approved/base"\n')
        assert load_config(project, {**env, "QATLIB_PROFILE": ""}).exports[
            ("packages", "Base", "cache_scope")] == "approved/base"
