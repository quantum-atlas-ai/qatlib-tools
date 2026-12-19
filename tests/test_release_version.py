from importlib.metadata import version
from pathlib import Path
import shutil

import pytest

from qatlib.cli import main as qatlib_main
from qatlib_env import __version__
from qatlib_env.__main__ import main as env_main
from qatlib_forge.cli import main as forge_main
from qatlib_search.lean_tools import main as lean_tools_main
from qatlib_search.retrieve import main as retrieve_main
from scripts.release_metadata import metadata


ROOT = Path(__file__).resolve().parents[1]


def test_release_version_matches_metadata_lock_changelog_and_clis(capsys):
    installed = version("qatlib")
    declared, notes = metadata(ROOT, f"v{installed}")
    assert str(declared) == __version__ == installed
    assert notes
    for name, main in (("qatlib", qatlib_main), ("qatlib-env", env_main), ("qatlib-forge", forge_main),
                       ("qatlib-retrieve", retrieve_main)):
        assert main(["--version"]) == 0
        assert capsys.readouterr().out == f"{name} {installed}\n"
    with pytest.raises(SystemExit) as exit_status:
        lean_tools_main(["--version"])
    assert exit_status.value.code == 0
    assert capsys.readouterr().out == f"qatlib-lean-tools {installed}\n"
    with pytest.raises(ValueError, match="does not match"):
        metadata(ROOT, "v-mismatched")


def test_release_channels_are_mutually_exclusive(tmp_path):
    for path in ("pyproject.toml", "uv.lock", "CHANGELOG.md"):
        shutil.copyfile(ROOT / path, tmp_path / path)
    formal = str(metadata(tmp_path)[0])
    assert str(metadata(tmp_path, f"v{formal}", channel="pypi")[0]) == formal
    with pytest.raises(ValueError, match="TestPyPI requires a prerelease"):
        metadata(tmp_path, channel="testpypi")

    candidate = f"{formal}rc1"
    for filename, before, after in (
        ("pyproject.toml", f'version = "{formal}"', f'version = "{candidate}"'),
        ("uv.lock", f'name = "qatlib"\nversion = "{formal}"', f'name = "Qatlib"\nversion = "{candidate}"'),
        ("CHANGELOG.md", f"v{formal} (", f"v{candidate} ("),
    ):
        path = tmp_path / filename
        path.write_text(path.read_text(encoding="utf-8").replace(before, after, 1), encoding="utf-8")
    assert str(metadata(tmp_path, channel="testpypi")[0]) == candidate
    with pytest.raises(ValueError, match="PyPI requires a formal release"):
        metadata(tmp_path, f"v{candidate}", channel="pypi")
    with pytest.raises(ValueError, match="TestPyPI requires a prerelease"):
        metadata(tmp_path, f"v{candidate}", channel="testpypi")

    with (tmp_path / "uv.lock").open("a", encoding="utf-8") as lock:
        lock.write(f'\n[[package]]\nname = "qatlib"\nversion = "{candidate}"\nsource = {{ editable = "." }}\n')
    with pytest.raises(ValueError, match="uv.lock does not match"):
        metadata(tmp_path, channel="testpypi")


def test_version_metadata_falls_back_only_when_new_distribution_is_missing(monkeypatch):
    from importlib import metadata
    from qatlib import distribution_version

    lookups = []

    def installed_version(name):
        lookups.append(name)
        if name == "qatlib":
            raise metadata.PackageNotFoundError(name)
        return "0.3.0"

    monkeypatch.setattr(metadata, "version", installed_version)
    assert distribution_version() == "0.3.0"
    assert lookups == ["qatlib", "qatlib-tools"]
