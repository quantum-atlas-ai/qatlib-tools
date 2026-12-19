"""Restore an official Qatlib dependency with Lake's native, cache-only module selection."""
from __future__ import annotations

import os
from pathlib import Path
import re

from qatlib.env import admission, budget, github_transport, prepare, toolchain, workspace
from qatlib.env.admission import CacheError
from qatlib.env.artifact_state import SOURCE_PATHS, artifact_present, local_olean_issues
from qatlib.env.cache import cache_activity
from qatlib.env.file_lock import locked_until
from qatlib.env.singleflight import key_lock
from qatlib.lean.source import import_header
from qatlib.project.config import load_config
from qatlib.project.envvars import env_value
from qatlib.project.git import source_scope
from qatlib.project.git_identity import assert_clean_git_sources
from qatlib.project.inheritance import group

MODULE = re.compile(r"Qatlib(?:\.[^\W\d][\w']*)+")
OFFICIAL = "https://github.com/quantum-atlas-ai/qatlib"


def _pin(project: Path) -> str:
    for dep in workspace.manifest(project)["packages"]:
        if (dep.get("name") == "Qatlib" and dep.get("type") == "git" and not dep.get("subDir")
                and dep.get("url") in (OFFICIAL, OFFICIAL + ".git")
                and isinstance(dep.get("rev"), str) and re.fullmatch("[0-9a-f]{40}", dep["rev"])):
            return dep["rev"]
    raise CacheError("cache get-qatlib requires an official Qatlib Git dependency locked to a full SHA")


def _closure(root: Path, modules: tuple[str, ...]):
    """Enumerate exact Qatlib inputs and Mathlib boundaries, without elaborating a project."""
    pending = list(modules)
    names, mathlib = set(), set()
    while pending:
        name = pending.pop()
        if name in names:
            continue
        if not MODULE.fullmatch(name):
            raise CacheError("a focused import must be a dotted Qatlib module")
        path = root.joinpath(*name.split(".")).with_suffix(".lean")
        if not path.is_file() or path.resolve() != path:
            raise CacheError(f"missing or redirected Qatlib module: {name}")
        names.add(name)
        imports, _ = import_header(path.read_text(encoding="utf-8"))
        for dep in imports:
            if dep.split(".")[0] == "Qatlib":
                pending.append(dep)
            elif budget.MATHLIB_MODULE.fullmatch(dep):
                mathlib.add(dep)
    return names, sorted(mathlib)


def _restore_mathlib(project, env, cache, roots, deadline):
    if not roots:
        return
    revision = budget.official_mathlib_pin(project)
    if not revision:
        raise CacheError("--with-mathlib requires the official locked Mathlib dependency")
    package = project / ".lake/packages/mathlib"
    assert_clean_git_sources(package, expected_head=revision, reject_untracked=True,
                             derived_prefixes=(b".lake/",), deadline=deadline)
    with key_lock(cache, "mathlib", deadline=deadline):
        # Do not turn long argument lists into a request for all of Mathlib.
        for offset in range(0, len(roots), 100):
            command = ["lake", "exe", "mathlib/cache", "get", *roots[offset:offset + 100]]
            if not budget.mathlib_cache_get(command, project):
                raise CacheError("invalid locked Mathlib cache request")
            prepare._cache_run(command, project, env)


def _ready(root: Path, names: set[str]) -> bool:
    library = root / ".lake/build/lib/lean"
    for name in names:
        rel = Path(*name.split("."))
        olean = (library / rel).with_suffix(".olean")
        if (not artifact_present(olean.with_suffix(".trace"))
                or any(local_olean_issues(olean, (root / rel).with_suffix(".lean")))):
            return False
    return True


def _selected(project, env, modules, package, root, cache, names, roots, deadline, with_mathlib,
              selection=None):
    if _ready(root, names):
        # A trace is only a reason to try. Lake must accept all targets without any fetch or build.
        result = prepare._cache_run(
            ["lake", "--no-build", "--no-cache", "build", *("Qatlib/+" + n for n in modules)],
            project, {**env, "LAKE_ARTIFACT_CACHE": "false", "LAKE_NO_CACHE": "true"}, allow_local_miss=True)
        if not result.returncode:
            return "verified-local"
    if with_mathlib:
        _restore_mathlib(project, env, cache, roots, deadline)
    result = prepare.restore_repository(project, root, {**env, "LAKE_RESTORE_ARTIFACTS": "true"},
                                        package_config=package, only_modules=modules,
                                        **({"signed_selection": selection} if selection else {}))
    if result in ("missing", "unconfigured"):
        raise CacheError("no Qatlib cache mapping for this revision or input tree")
    if not _ready(root, names):
        raise CacheError("Lake did not materialize every requested Qatlib module and trace")
    return result


def _restore(project, env, modules, with_mathlib, *, inputs=None, args=None, installed=None):
    cache = workspace.cache_directory(project, env)
    if cache is None:
        raise CacheError("cache get-qatlib requires an enabled Lake cache")
    timeout = env_value(env, "QATLIB_STAGE_DEADLINE", None)
    deadline = float(timeout) if timeout else None
    worktree_lock = project / ".lake/.prepare.lock"
    if workspace.redirected_directory(worktree_lock):
        raise CacheError("redirected worktree preparation lock")
    with locked_until(worktree_lock, deadline):
        lock = project / "lake-manifest.json"
        previous = lock.read_bytes()
        revision = _pin(project)
        policy = load_config(project, env)
        package = group(policy.exports, "packages", "Qatlib")
        if package.get("enabled") is False or package.get("provider", "lake") != "lake":
            raise CacheError("the Qatlib package does not have an enabled Lake provider")
        if with_mathlib and group(policy.exports, "packages", "mathlib").get("enabled") is False:
            raise CacheError("the Mathlib package is disabled")
        prepare.validate_cache(cache)
        if not prepare._locked_dependencies(project):
            if inputs:
                raise CacheError("project selection requires all locked dependency sources")
            workspace.resolve_dependencies(project, env)
        root = project / ".lake/packages/Qatlib"

        def check_inputs():
            if (lock.read_bytes() != previous or not prepare._locked_dependencies(project)
                    or os.path.lexists(project / ".lake/package-overrides.json")):
                raise CacheError("dependency lock or checkout changed during focused restoration")
            assert_clean_git_sources(root, SOURCE_PATHS, expected_head=revision, reject_untracked=True,
                                     ignored_paths=SOURCE_PATHS, derived_prefixes=(b".lake/",), deadline=deadline)

            if inputs:
                from qatlib.env.project_inputs import check_project_pins
                check_project_pins(project, root, revision, deadline)

        check_inputs()
        if workspace.package_name(root) != "Qatlib":
            raise CacheError("locked dependency has a different package name")
        names, roots = _closure(root, modules)
        selection = None
        details = {}
        if inputs:
            from qatlib.env.project_inputs import discover
            from qatlib.env.signed_selection import verified_selection

            roots = sorted(set(roots).union(inputs.mathlib))
            selection = verified_selection(project, root, revision, names, args, installed)
            details = {**selection.evidence(), "lean_files": list(inputs.files),
                       "embedded_consumers": list(inputs.embedded), "consumer_digest": inputs.digest,
                       "selected_modules": sorted(names)}
            if args.plan_from:
                selection.check_mapping(args.plan_from.read_bytes())
                check_inputs()
                if discover(project) != inputs:
                    raise CacheError("consumer inputs changed during project planning")
                return {"status": "planned", "revision": revision, "modules": list(modules),
                        "qatlib_modules": len(names), "mathlib_roots": roots, **details}
        # Manifest and Mathlib fetches take locks in the main pool. Keep the outer key space separate.
        with cache_activity(cache, deadline=deadline), key_lock(cache / ".qatlib-focused", revision, deadline=deadline):
            result = _selected(project, env, modules, package, root, cache, names, roots, deadline, with_mathlib,
                               selection)
            check_inputs()
            if selection:
                selection.verify_outputs(root)
                if discover(project) != inputs:
                    raise CacheError("consumer inputs changed during project restoration")
        return {**details, "status": "ok", "revision": revision, "modules": list(modules),
                "qatlib_modules": len(names), "mathlib_roots": roots, "mapping": result,
                "cache": str(cache), "with_mathlib": with_mathlib}


def get_qatlib(args, project, env):
    from qatlib._commands.result import UsageError

    evidence = (args.receipt, args.signature, args.trusted_key)
    inputs = None
    if args.project_inputs:
        from qatlib.env.project_inputs import discover

        if args.modules or not all(evidence) or (args.with_mathlib and args.plan_from):
            raise UsageError("project selection requires a receipt, signature and external trusted key, "
                             "without explicit module names or a Mathlib bootstrap during planning")
        inputs = discover(project)
    elif any(evidence) or args.plan_from:
        raise UsageError("receipt and planning options require --project-inputs")
    modules = inputs.modules if inputs else tuple(dict.fromkeys(args.modules))
    if not modules or not all(MODULE.fullmatch(m) for m in modules):
        raise UsageError("specify one or more dotted Qatlib modules, without a facet or package prefix")
    if args.gh_proxy is not None:
        env = {**env, github_transport.KEY: args.gh_proxy}
    installed = toolchain.resolve_installed_toolchain(project, env)
    env = workspace.environment(project, base_env=installed.environment(env), create_cache=False)
    with source_scope(project, env), admission.waiting(args.wait_admission):
        return _restore(project, env, modules, args.with_mathlib, inputs=inputs, args=args, installed=installed)
