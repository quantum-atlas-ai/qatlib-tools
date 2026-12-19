"""Collect project-wide Lean inputs for cache planning, without evaluating any project code."""
from __future__ import annotations

import ast
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import subprocess
import tomllib

from qatlib.env import workspace
from qatlib.env.admission import CacheError
from qatlib.env.artifact_state import SOURCE_PATHS
from qatlib.project.git_identity import assert_clean_git_sources
from qatlib.lean.source import import_header


@dataclass(frozen=True)
class ProjectInputs:
    files: tuple[str, ...]
    embedded: tuple[str, ...]
    modules: tuple[str, ...]
    mathlib: tuple[str, ...]
    digest: str


def _git(root, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1", GIT_OPTIONAL_LOCKS="0")
    return subprocess.check_output(["git", "-c", "core.fsmonitor=false", "-C", root, *args],
                                   env=env, stderr=subprocess.PIPE, timeout=60)


def _sources(project: Path):
    if _git(project, "rev-parse", "--show-prefix").strip():
        raise CacheError("project inputs require the root of a Git checkout")
    specs = ["*.lean", "*.py", ":(exclude).lake/**"]
    paths = _git(project, "ls-files", "--cached", "--others", "--exclude-standard", "-z", "--", *specs)
    ignored = _git(project, "ls-files", "--others", "--ignored", "--exclude-standard", "-z",
                   "--", "*.lean", ":(exclude).lake/**")
    if any(name.endswith(b".lean") for name in ignored.split(b"\0")):
        raise CacheError("ignored Lean inputs outside .lake would make the cache selection incomplete")
    return sorted({path.decode("utf-8") for path in paths.split(b"\0") if path.endswith((b".lean", b".py"))})


def _literals(path: str, text: str):
    """Identify module-level Lean source literals. Refuse computed probe inputs."""
    try:
        tree = ast.parse(text, filename=path)
    except SyntaxError as exc:
        raise CacheError(f"cannot inspect Python consumers in {path}") from exc
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        names = [target.id for target in targets if isinstance(target, ast.Name)]
        probe = any(n in ("PROBE_SOURCE", "LEAN_SOURCE") or n.endswith(("_LEAN_SOURCE", "_PROBE_SOURCE"))
                    for n in names)
        if not probe and node not in tree.body:
            continue
        value = node.value
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            if probe or ("import" in value.value and "Qatlib" in value.value):
                yield f"{path}:{node.lineno}", value.value
        elif probe or (value and any(isinstance(child, ast.Constant) and isinstance(child.value, str)
                                     and "import Qatlib" in child.value for child in ast.walk(value))):
            raise CacheError(f"cannot statically resolve embedded Lean input in {path}:{node.lineno}")


def discover(project: Path) -> ProjectInputs:
    """Include the local root, standalone Lean files and literal Python probes in one snapshot."""
    direct, mathlib = set(), set()
    files, embedded = [], []
    digest = hashlib.sha256()
    for relative in [*_sources(project), "lakefile.toml", "lake-manifest.json", "lean-toolchain"]:
        source = project / relative
        if not source.is_file() or source.resolve() != source:
            raise CacheError(f"missing or redirected project input: {relative}")
        raw = source.read_bytes()
        digest.update(relative.encode() + b"\0" + hashlib.sha256(raw).digest())
        if relative.endswith(".lean"):
            files.append(relative)
            texts = [(relative, raw.decode("utf-8"))]
        elif relative.endswith(".py"):
            texts = _literals(relative, raw.decode("utf-8"))
        else:
            continue
        for name, text in texts:
            try:
                imports, _ = import_header(text)
            except ValueError as error:
                raise CacheError(f"cannot resolve imports safely in {name}") from error
            if relative.endswith(".py") and imports:
                embedded.append(name)
            for module in imports:
                if "«" in module:
                    raise CacheError(f"{name}: escaped module names require full preparation")
                if module in {"Qatlib", "Mathlib"}:
                    raise CacheError(f"{name}: aggregate imports require full preparation")
                if module.startswith("Qatlib."):
                    direct.add(module)
                if module.startswith("Mathlib."):
                    mathlib.add(module)
    if not direct:
        raise CacheError("no explicit Qatlib imports in project sources or embedded consumers")
    return ProjectInputs(tuple(files), tuple(embedded), tuple(sorted(direct)),
                         tuple(sorted(mathlib)), digest.hexdigest())


def check_project_pins(project: Path, root: Path, revision: str, deadline: float | None) -> None:
    """Require a single direct Qatlib pin and the same upstream Git dependency closure."""
    def indexed(path):
        entries = workspace.manifest(path)["packages"]
        if any(item.get("type") != "git" for item in entries):
            raise CacheError("project selection requires Git dependency locks")
        return {item["name"]: item for item in entries}

    actual, upstream = indexed(project), indexed(root)
    pin = actual.pop("Qatlib")
    config = tomllib.loads((project / "lakefile.toml").read_text(encoding="utf-8"))
    spec = [p for p in config.get("require", []) if p.get("name") == "Qatlib"]
    if ((project / "lakefile.lean").exists() or pin.get("inputRev") != revision
            or pin.get("inherited") is not False or spec != [dict(name="Qatlib", git=pin["url"], rev=revision)]):
        raise CacheError("project selection requires a direct full Git pin in lakefile.toml and lake-manifest.json")
    if actual.keys() != upstream.keys():
        raise CacheError("project dependency set differs from the locked Qatlib closure")
    for name, entry in upstream.items():
        if dict(actual[name], inherited=True) != dict(entry, inherited=True):
            raise CacheError(f"dependency pin differs from the locked Qatlib closure: {name}")
        path = project / ".lake/packages" / name.strip("«»")
        assert_clean_git_sources(path, SOURCE_PATHS, expected_head=entry["rev"], reject_untracked=True,
                                 ignored_paths=SOURCE_PATHS, derived_prefixes=(b".lake/",), deadline=deadline)
