"""Offline fixture helpers for mocked and real preinstalled Lean toolchains."""

LOCK = "leanprover/lean4:v4.35.0"
SLOT = "leanprover--lean4---v4.35.0"


def install_fixture(root, suffix=None):
    base = root / "toolchains" / SLOT
    extensions = ("", ".exe") if suffix is None else (suffix,)
    for name in ("lib/lean/Init.olean", *(f"bin/{binary}{extension}" for extension in extensions
                                        for binary in ("lean", "lake"))):
        path = base / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"fixture")
    return base


def toolchain_env(project, home):
    (project / "lean-toolchain").write_text(LOCK + "\n", encoding="utf-8")
    install_fixture(home)
    return {"ELAN_HOME": str(home)}


def real_tools(project, env):
    """Use a complete installed slot without invoking an unpinned Elan proxy."""
    import os
    from pathlib import Path
    import shutil
    import time
    import unittest

    from qatlib.env.toolchain import elan_home, resolve_installed_toolchain

    (project / "lean-toolchain").write_text(LOCK + "\n", encoding="utf-8")
    # Bound the whole fixture as well as each command, including nested cache work.
    now = time.monotonic()
    deadline = min(float(env.get("QATLIB_STAGE_DEADLINE", "inf")), now + 180)
    env = {**env, "ELAN_TOOLCHAIN": LOCK, "GIT_TERMINAL_PROMPT": "0",
           "QATLIB_STAGE_TIMEOUT": "120", "QATLIB_MODULE_TIMEOUT": "90",
           "QATLIB_STAGE_DEADLINE": str(deadline)}
    home = elan_home(env).resolve()
    if not os.path.lexists(home / "toolchains" / SLOT):
        # A native distribution on PATH is also usable. Elan shims have no
        # adjacent sysroot. The production resolver rejects proxy hardlinks
        # and verifies the version and prefix of an external installation.
        executable = shutil.which("lean", path=env.get("PATH", ""))
        native = Path(executable).resolve().parent.parent if executable else None
        if not native or native == home or not (native / "lib/lean/Init.olean").is_file():
            raise unittest.SkipTest("Lean 4.35.0 is not preinstalled; offline test")
        env["QATLIB_REAL_SYSROOT"] = str(native)
    # An incomplete or mismatched installation is a failure, never a skip.
    tools = resolve_installed_toolchain(project, {**env, "QATLIB_STAGE_DEADLINE": str(min(deadline, now + 30))})
    return tools, tools.environment(env)


def fixture_command(command, *, cwd, env, timeout=120, **kwargs):
    """Run a fixture with a bounded, owned process tree, including on failure."""
    import subprocess

    from qatlib.env import supervisor

    if command[0] in ("lean", "lake"):
        from qatlib.env.toolchain import resolve_installed_toolchain
        installed = resolve_installed_toolchain(cwd, env)
        command = [str(getattr(installed, command[0])), *command[1:]]
    try:
        return supervisor.run(command, cwd=cwd, env=env, timeout=timeout, **kwargs)
    except subprocess.TimeoutExpired:
        raise AssertionError(f"fixture process exceeded its deadline (command budget {timeout}s)") from None
