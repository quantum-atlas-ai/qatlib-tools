"""Preflight local Git objects before asking Lake to materialize locked packages."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import time

from qatlib.env import diagnostics, supervisor, toolchain, workspace
from qatlib.env.admission import CacheError
from qatlib.project.envvars import env_value
from qatlib.env.file_lock import locked_until
from qatlib.project.inheritance import group
from qatlib.project.git import local_source as _local_source, repository_identity as _identity
from qatlib.project.git import package_candidates, source_roots


def git_environment(env):
    # Do not inherit object stores, URL rewrites, credentials, init templates,
    # protocol settings, or global filters.
    settings = {
        "protocol.allow": "never", "protocol.file.allow": "always",
        "init.templateDir": "",
        # Lake requests tree:0. Git clears command-scope config before starting
        # the local server, so disable filtering in upload-pack itself.
        "remote.origin.uploadpack": (
            "git --no-replace-objects -c uploadpack.allowFilter=false upload-pack"
        ),
        "fetch.recurseSubmodules": "false", "submodule.recurse": "false", "gc.auto": "0",
    }
    if os.name == "nt":
        settings.update({"core.autocrlf": "input", "core.longpaths": "true"})
    child = {key: value for key, value in env.items() if not key.upper().startswith("GIT_")}
    child.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                 GIT_ALLOW_PROTOCOL="file", GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1",
                 GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", GIT_CONFIG_COUNT=str(len(settings)))
    for index, (key, value) in enumerate(settings.items()):
        child[f"GIT_CONFIG_KEY_{index}"] = key
        child[f"GIT_CONFIG_VALUE_{index}"] = value
    return child


def _check_deadline(deadline, command):
    remaining = deadline - time.monotonic() if deadline is not None else 300
    if remaining <= 0:
        raise subprocess.TimeoutExpired(command, 0)
    return min(remaining, 300)


def _git(repo, env, deadline, *args, input=None, stdout=subprocess.PIPE):
    # These read-only probes run with every Git transport disabled.
    command = ["git", "--git-dir", str(repo), *args]
    return subprocess.run(command, env=env, input=input, stdout=stdout, stderr=subprocess.PIPE,
                          encoding="utf-8", errors="surrogateescape",
                          timeout=_check_deadline(deadline, command))


def _worktree_source(path, project):
    return path == project or any(path.is_relative_to(project / name) for name in (".git", ".lake"))


def _object_store_problem(objects, deadline):
    pending = [objects]
    while pending:
        _check_deadline(deadline, "offline object store inspection")
        # DirEntry uses filesystem enumeration metadata instead of stat-ing every
        # loose object. We still reject redirected loose files as well as directories.
        with os.scandir(pending.pop()) as entries:
            for index, item in enumerate(entries):
                if index % 1024 == 0:
                    _check_deadline(deadline, "offline object store inspection")
                if item.is_symlink() or (os.name == "nt" and
                        item.stat(follow_symlinks=False).st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                    return "redirected Git object store"
                if item.name in {"alternates", "http-alternates"}:
                    return "Git object store uses alternates"
                if item.name.endswith(".promisor"):
                    return "promisor pack in Git object store"
                if item.is_dir(follow_symlinks=False):
                    pending.append(item.path)
                elif not item.is_file(follow_symlinks=False):
                    return "non-regular entry in Git object store"
    return None


def _revision_problem(repo, rev, env, deadline):
    snapshot = _git(repo, env, deadline, "rev-list", "--objects", "--no-object-names",
                    "--missing=print", "--no-walk", rev)
    objects = snapshot.stdout.splitlines(keepends=True)
    if snapshot.returncode or not objects or any(line.startswith("?") for line in objects):
        return "locked snapshot has missing or unreadable objects"

    # Read only the locked snapshot's payloads. Git's object list alone can't
    # distinguish a present blob from a damaged compressed payload. Full pack
    # transfer checks historical trees and blobs during materialization.
    batches = 2 if len(objects) >= 4096 else 1
    with ThreadPoolExecutor(max_workers=batches + 1) as checks:
        # A commit-graph can describe a parent whose commit object is absent.
        ancestry = checks.submit(_git, repo, env, deadline, "-c", "core.commitGraph=false",
                                 "rev-list", "--count", rev)
        payloads = [checks.submit(_git, repo, env, deadline, "cat-file", "--batch", "--buffer",
                                  input="".join(objects[index::batches]), stdout=subprocess.DEVNULL)
                    for index in range(batches)]
        if ancestry.result().returncode:
            return "locked commit ancestry is corrupt or incomplete"
        for payload in payloads:
            result = payload.result()
            if result.returncode or result.stderr:
                return "locked snapshot has missing or unreadable objects"
    return None


def _source_problem(candidate, project, entry, env, deadline):
    if _worktree_source(candidate, project):
        return "self-referential worktree source"
    if not candidate.is_dir():
        return "local repository is missing"
    git_dir = candidate / ".git"
    if not git_dir.exists() and (candidate / "HEAD").is_file():
        git_dir = candidate  # bare repository
    objects = git_dir / "objects"
    config = git_dir / "config"
    if (not objects.is_dir() or not config.is_file()
            or any(workspace.redirected_directory(p) for p in (git_dir, objects, config))
            or (git_dir / "commondir").exists()):
        return "repository lacks an independent local object store"

    config_keys = _git(git_dir, env, deadline, "config", "--local", "--no-includes", "--name-only", "--list")
    if config_keys.returncode:
        return "Git configuration is unreadable"
    keys = config_keys.stdout.lower().splitlines()
    if any(k.startswith(("include.", "includeif.")) for k in keys):
        return "Git configuration includes another file"
    shallow = _git(git_dir, env, deadline, "rev-parse", "--is-shallow-repository")
    if shallow.returncode or shallow.stdout.strip() != "false":
        return "shallow or unreadable Git repository"
    if ("extensions.partialclone" in keys
            or any(k.startswith("remote.") and k.endswith(".promisor") for k in keys)):
        return "promisor or partial Git repository"
    if problem := _object_store_problem(objects, deadline):
        return problem
    if (git_dir / "info/grafts").exists():
        return "Git history uses grafts"

    expected = _identity(entry.get("url"), project)
    remote = _git(git_dir, env, deadline, "config", "--local", "--get-all", "remote.origin.url")
    origins = remote.stdout.splitlines() if remote.returncode == 0 else []
    origin = _identity(origins[0], candidate) if len(origins) == 1 else None
    if origin and origin[0] == "local" and (
            _worktree_source(origin[1], project) or _worktree_source(origin[1], candidate)):
        return "self-referential Git origin"
    if len(origins) > 1 or expected is None or expected not in {origin, ("local", candidate)}:
        return "canonical repository identity does not match the lock"
    rev = entry["rev"]
    commit = _git(git_dir, env, deadline, "rev-parse", "--verify", rev + "^{commit}")
    if commit.returncode or commit.stdout.strip() != rev:
        return "locked commit is absent"
    return _revision_problem(git_dir, rev, env, deadline)


def _overrides(env, packages):
    names = {entry["name"].strip("«»") for entry in packages if entry.get("type", "git") == "git"}

    def unique(pairs):
        entries = dict(pairs)
        if len(entries) != len(pairs):
            raise ValueError
        return entries

    try:
        entries = json.loads(env.get("LAKE_PKG_URL_MAP", "{}"), object_pairs_hook=unique)
        if not isinstance(entries, dict):
            raise ValueError
        urls = {}
        for key, value in entries.items():
            name = key.strip("«»")
            if name not in names or name in urls or not isinstance(value, str) or not value:
                raise ValueError
            urls[name] = value
        return urls
    except (TypeError, ValueError) as error:
        raise CacheError("offline LAKE_PKG_URL_MAP must map unique locked Git package names to local sources") from error


def _select_source(project, entry, candidates, env, deadline):
    name, rev = entry["name"].strip("«»"), entry["rev"]
    problems = []
    for value, root in dict.fromkeys(candidates):
        path = _local_source(value, project, resolve=False)
        if path is None:
            problems.append("network URL or invalid local source")
            continue
        try:
            candidate = path.resolve()
            if workspace.redirected_directory(path) or (root is not None and candidate != path):
                problems.append("redirected local repository")
                continue
            problem = _source_problem(candidate, project, entry, env, deadline)
        except (OSError, RuntimeError, ValueError):
            problem = "local repository is unreadable"
        if problem is None:
            return candidate.as_uri()
        problems.append(problem)
    details = "; ".join(dict.fromkeys(problems)) if problems else "no local mirror or source configured"
    raise CacheError(f"offline dependency {name} ({rev}): {details}")


def resolve(project, env, source, lock, missing, config, deadline):
    """Validate every source before starting Lake. Only pass verified file URLs."""
    packages = lock["packages"]
    explicit = _overrides(env, packages)
    missing_names = {entry["name"].strip("«»") for entry in missing}
    child = git_environment(env)
    preflight = {**child, "GIT_ALLOW_PROTOCOL": ""}
    roots = source_roots(project, env, source)
    mirror = roots.mirror
    urls = {}
    warm = []
    held_locks = set()
    with ExitStack() as stack:
        for entry in sorted(packages, key=lambda entry: entry["name"].strip("«»").casefold()):
            name = entry["name"].strip("«»")
            if entry.get("type", "git") != "git":
                if name in missing_names:
                    raise CacheError(f"offline path dependency {name} is missing")
                continue
            if name not in missing_names:
                warm.append(entry)
                if name not in explicit:
                    continue
            else:
                target = project / ".lake/packages" / name
                if target.exists() and (not target.is_dir() or any(target.iterdir())):
                    raise CacheError(f"offline checkout for {name} exists and differs from the lock")

            if mirror is not None and mirror.resolve() == mirror and (mirror / ".lake/packages").is_dir():
                mirror_lock = workspace.mirror_lock_path(mirror, name)
                if any(workspace.redirected_directory(p) for p in (mirror_lock.parent, mirror_lock)):
                    raise CacheError(f"redirected offline mirror lock for {name}")
                if mirror_lock not in held_locks:
                    stack.enter_context(locked_until(mirror_lock, deadline))
                    held_locks.add(mirror_lock)
            if name in explicit:
                candidates = [(explicit[name], None)]
            else:
                hint = group(config.exports, "packages", name).get("mirror")
                candidates = [(hint, None)] if hint else []
                for root in roots.candidates():
                    candidates.extend((str(path), root) for path in package_candidates(root, name))
                if _local_source(entry.get("url"), project) is not None:
                    candidates.append((entry["url"], None))
            url = _select_source(project, entry, candidates, preflight, deadline)
            if name in missing_names:
                urls[entry["name"]] = url

        if not urls:
            return {}
        installed = toolchain.resolve_installed_toolchain(project, env)
        child.update(LAKE_PKG_URL_MAP=json.dumps(urls), LAKE_NO_CACHE="true",
                     MATHLIB_NO_CACHE_ON_UPDATE="1")
        command = [str(installed.lake), "resolve-deps"]
        if warm:
            # Lake otherwise rewrites origin even when the exact HEAD is present.
            # Present already verified worktrees as local paths for this invocation.
            directory = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=project / ".lake")))
            overrides = directory / "warm-packages.json"
            entries = []
            for entry in warm:
                checkout = Path(".lake/packages") / entry["name"].strip("«»")
                path = checkout / (entry.get("subDir") or "")
                if not (project / path).resolve().is_relative_to(project / checkout):
                    raise CacheError(f"offline Git package directory leaves its checkout: {entry['name']}")
                metadata = {key: entry[key] for key in ("name", "scope", "inherited", "configFile", "manifestFile")
                            if key in entry}
                entries.append({**metadata, "type": "path", "dir": path.as_posix(), "copy": False})
            overrides.write_text(json.dumps({"version": lock.get("version", "1.0.0"), "packages": entries}),
                                 encoding="utf-8")
            command.extend(("--packages", str(overrides)))
        try:
            stage_timeout = float(env_value(env, "QATLIB_STAGE_TIMEOUT", "10800")) or None
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(command, 0)
                stage_timeout = min(stage_timeout, remaining) if stage_timeout else remaining
            supervisor.run(command, cwd=project, env=child, check=True,
                           stdout=diagnostics.command_stdout(), stderr=subprocess.PIPE, text=True,
                           encoding="utf-8", errors="replace",
                           timeout=stage_timeout)
        except subprocess.CalledProcessError as error:
            detail = workspace.git_diagnostic(error.stderr, env)
            raise CacheError(f"offline Lake could not resolve locked dependencies (exit {error.returncode})"
                             + (f": {detail}" if detail else "")) from error
        return urls
