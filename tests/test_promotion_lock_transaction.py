"""Exercise a controlled dependency update on disposable files. Lake is mocked."""
import argparse
import json
import subprocess
from unittest.mock import Mock

import pytest

from qatlib.env import promotion, workspace
from tests._git_fixture import snapshot


def arguments(action, expected, *args):
    parser = argparse.ArgumentParser()
    promotion.add_parser(parser.add_subparsers(dest="command"))
    return parser.parse_args(["promotion", action, "--package", "Up", "--expected-rev", expected, *args])


def lock(rev, extra=None):
    packages = [{"name": "Up", "rev": rev}, {"name": "Other", "rev": "b"*40}]
    if extra:
        packages.append(extra)
    return (json.dumps({"packages": packages}, indent=2) + "\n").encode()


@pytest.fixture
def pair(tmp_path, monkeypatch):
    root = tmp_path / "work"
    target = root / ".lake/packages/Up"
    for directory, name, module in ((root, "Dev", "Local"), (target, "Up", "New")):
        (directory / name).mkdir(parents=True)
        (directory / "lakefile.toml").write_text(f'name="{name}"\n[[lean_lib]]\nname="{name}"\n')
        (directory / name / (module + ".lean")).write_bytes(f"def {name}.answer := 1\n".encode())
    subprocess.run(["git", "init", "-q", str(target)], check=True)
    revision = snapshot(target)
    manifest = root / "lake-manifest.json"
    manifest.write_bytes(lock("a"*40))
    env = {"LAKE_PKG_URL_MAP": "fixture"}
    monkeypatch.setattr(workspace, "environment", Mock(return_value=env))

    def update(command, **kwargs):
        assert command == ["lake", "update", "Up"] and kwargs["cwd"] == root
        assert "LAKE_PKG_URL_MAP" not in kwargs["env"]
        manifest.write_bytes(lock(revision))

    monkeypatch.setattr(workspace, "run", Mock(side_effect=update))
    return root, target, revision, manifest


def test_expected_rev_verifies_source_once_and_keeps_unrelated_pins(pair):
    root, _, rev, manifest = pair
    assert promotion.execute(root, arguments("bump-lock", rev))["revision"] == rev
    assert manifest.read_bytes() == lock(rev)
    assert "LAKE_PKG_URL_MAP" in workspace.environment.return_value
    assert promotion.execute(root, arguments("verify-lock", rev))["revision"] == rev
    with pytest.raises(ValueError, match="expected"):
        promotion.execute(root, arguments("verify-lock", "c"*40))
    workspace.run.assert_called_once()


@pytest.mark.parametrize("what", ["unexpected", "other", "invalid", "duplicate", "missing", "timeout", "cancel", "dirty"])
def test_failed_update_rolls_back_the_entire_manifest(pair, what):
    root, target, rev, manifest = pair
    before = manifest.read_bytes()

    def update(*args, **kwargs):
        manifest.write_bytes(lock(rev))
        if what == "unexpected":
            manifest.write_bytes(lock("c"*40))
        elif what == "other":
            manifest.write_bytes(lock(rev).replace(b"b"*40, b"d"*40))
        elif what == "invalid":
            manifest.write_bytes(b"{")
        elif what == "duplicate":
            manifest.write_bytes(lock(rev, {"name": "Other", "rev": "b"*40}))
        elif what == "missing":
            manifest.unlink()
        elif what == "timeout":
            raise subprocess.TimeoutExpired(["lake"], 1)
        elif what == "cancel":
            raise KeyboardInterrupt()
        elif what == "dirty":
            (target / "Up/New.lean").write_bytes(b"def Up.answer := 2\n")
    workspace.run.side_effect = update
    error = {"timeout": subprocess.TimeoutExpired, "cancel": KeyboardInterrupt,
             "missing": FileNotFoundError}.get(what, ValueError)
    with pytest.raises(error):
        promotion.execute(root, arguments("bump-lock", rev))
    assert manifest.read_bytes() == before


def test_invalid_revision_rejected_before_lake(pair):
    root, _, _, _ = pair
    with pytest.raises(ValueError, match="40-character"):
        promotion.execute(root, arguments("bump-lock", "HEAD"))
    workspace.run.assert_not_called()


def test_retirement_rejects_same_paths_and_checks_both_names(pair):
    root, _, rev, manifest = pair
    manifest.write_bytes(lock(rev))
    (root / "Dev/New.lean").write_text("def Dev.independent := 1\n")
    path = root / "mapping.toml"
    path.write_text('[[rename]]\nold="Dev.answer"\nnew="Up.absent"\nreason="move"\n')
    args = arguments("check-retired", rev, "--migration-map", "mapping.toml")
    report = promotion.execute(root, args)
    assert report["stats"]["colliding_module_paths"] == 1
    assert any("mapped retired source remains" in s for s in report["errors"])
    assert any("mapped public destination missing" in s for s in report["errors"])
    (root / "Dev/New.lean").rename(root / "Dev/Independent.lean")
    (root / "Dev/Local.lean").write_text("def Dev.unrelated := 1\n")
    path.write_text('[[rename]]\nold="Dev.LocalOld"\nnew="Up.New"\nreason="module"\n'
                    '[[rename]]\nold="Dev.answer"\nnew="Up.answer"\nreason="theorem"\n')
    report = promotion.execute(root, args)
    assert report["errors"] == []
    workspace.run.assert_not_called()
