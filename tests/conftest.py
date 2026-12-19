"""Keep test builds and subprocesses out of the user's Qatlib storage."""

import json
import os
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def isolate_user_environment(tmp_path_factory, monkeypatch):
    original_home = Path.home()
    elan_home = Path(os.environ.get("ELAN_HOME") or original_home / ".elan").expanduser().absolute()
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or original_home / ".config")

    # The test runner and the publication hygiene checks have their own inputs.
    test_controls = {"QATLIB_TEST_ROOT", "QATLIB_HYGIENE_DENYLIST", "QATLIB_HYGIENE_STAGED"}
    for name in os.environ.keys() - test_controls:
        if name.startswith(("QATLIB_", "QATLAS_", "LAKE_", "LEAN_")):
            monkeypatch.delenv(name)
    for name in ("XDG_STATE_HOME", "XDG_CACHE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
                 "XDG_RUNTIME_DIR", "ELAN_TOOLCHAIN", "MATHLIB_NO_CACHE_ON_UPDATE"):
        monkeypatch.delenv(name, raising=False)

    home = tmp_path_factory.mktemp("qatlib-home")
    monkeypatch.setenv("HOME", str(home))
    if os.name == "nt":
        for name in ("USERPROFILE", "APPDATA", "LOCALAPPDATA"):
            monkeypatch.setenv(name, str(home))
    # Real-Lake tests use the preinstalled toolchain with a private cache.
    monkeypatch.setenv("ELAN_HOME", str(elan_home))
    monkeypatch.setenv("LAKE_CACHE_DIR", str(home / ".cache/lake"))

    # Keep both global Git configs, in Git's read order, so fixture commits
    # continue to use the user's hook policy after changing HOME and XDG.
    if "GIT_CONFIG_GLOBAL" not in os.environ:
        configs = [path for path in (config_home / "git/config", original_home / ".gitconfig") if path.is_file()]
        if configs:
            git_config = home / ".gitconfig"
            git_config.write_text("[include]\n" + "".join(
                f"\tpath = {json.dumps(path.absolute().as_posix(), ensure_ascii=False)}\n" for path in configs
            ), encoding="utf-8")
            monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(git_config))


def pytest_configure(config):
    # Read this before the isolation fixture strips inherited build controls.
    if os.environ.get("QATLIB_TEST_PROGRESS") == "1":
        from tests._ci_progress import TestProgress
        config.pluginmanager.register(TestProgress(), "qatlib-safe-progress")
