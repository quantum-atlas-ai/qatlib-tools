"""Run the normal managed prepare and cache-only check after init commits."""
from contextlib import contextmanager
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace

from qatlib._commands import workspace as command
from qatlib.env import toolchain

from . import presets


def _observed(path):
    # Use real file metadata as evidence, including new state on a failed stage.
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return (info.st_ino, info.st_mtime_ns, info.st_size)


@contextmanager
def _track(report):
    paths = [(item, Path(item["path"])) for item in report["planned_writes"]
             if item.get("conditional")]
    before = [_observed(path) for _, path in paths]
    try:
        yield
    finally:
        for (item, path), state in zip(paths, before):
            if _observed(path) not in (None, state):
                report["writes"].append({k: v for k, v in item.items() if k != "conditional"})


def run(plan, report):
    project = plan.target
    env = dict(os.environ)
    report["prepare_result"] = {"status": "failed"}
    report["smoke_result"] = {"status": "skipped"}
    with _track(report):
        report["prepare_result"] = command.managed(
            SimpleNamespace(command="prepare", install_toolchain=True, offline=False, hook=False),
            project, env, [], {},
        )
        report["smoke_result"] = {"status": "failed"}
        if plan.mode == "create":
            _check(project, project / f"{plan.package_name}.lean", env)
        else:
            # A probe exercises the dependency import without selecting or changing user source.
            with tempfile.TemporaryDirectory(prefix="qatlib-init-smoke-", dir=project / ".lake") as staging:
                file = Path(staging) / "Probe.lean"
                file.write_text(presets.probe(plan.preset == "qatlib"), encoding="utf-8")
                _check(project, file, env)
        module = presets.PROBE_MODULE if plan.preset == "qatlib" else "Init"
        report["smoke_result"] = {"status": "passed", "module": module}


def _check(project, file, env):
    command.managed(
        SimpleNamespace(command="check", file=file, no_prepare=True, allow_local_heavy=False,
                        full=False, modules=None, against=None, lint=False, test=False),
        project, env, [], {},
    )
