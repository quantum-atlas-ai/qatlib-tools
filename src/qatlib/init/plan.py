"""Read project inputs and compute the full init plan before taking a write lock."""
from __future__ import annotations

from dataclasses import dataclass, field
import difflib
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tomllib

from qatlib._commands.result import UsageError
from qatlib.env.toolchain import locked_toolchain
from qatlib.project import inheritance, lake
from qatlib.project.config import read_layer
from qatlib.project.git import read_environment, redirected_directory, repository_identity

from . import presets


LOCK = ".qatlib-init.lock"
LAKEFILES = {"lakefile.toml", "lakefile.lean"}
POLICY_FILES = ("qatlib.toml", "qatlib-env.toml", "pyproject.toml", "python/pyproject.toml")
INPUTS = LAKEFILES | set(POLICY_FILES) | {"lake-manifest.json", "lean-toolchain", "lake-cache.toml"}
UPDATE = "lake --keep-toolchain update Qatlib"
RESERVED = {
    "init", "lean", "lake", "main", "std", "qatlib", "mathlib", "physlib", "batteries", "aesop",
    "plausible", "leansearchclient", "importgraph", "proofwidgets", "qq", "cli",
    "aux", "con", "nul", "prn", *(f"{kind}{n}" for kind in ("com", "lpt") for n in range(10)),
}
LEAN_KEYWORDS = {"import", "prelude", "example", "namespace", "section", "theorem", "def", "end"}


class InitConflict(ValueError):
    def __init__(self, category, message):
        super().__init__(message)
        self.category = category


def digest(data):
    return hashlib.sha256(data).hexdigest()


def lstat(path):
    try:
        return path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None


def identity(info):
    return (info.st_dev, info.st_ino) if info else None


def package_name(name):
    if (not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", name)
            or name.casefold() in RESERVED or name in LEAN_KEYWORDS or len(name) > 250):
        raise UsageError(f"invalid project name {name!r}; use --name with a portable Lean identifier such as AtlasNotes")
    return name


def target_path(path):
    path = Path.cwd() / path.expanduser()
    try:
        path = path.resolve(strict=True) if path.name == ".." else path.parent.resolve(strict=True) / path.name
    except (FileNotFoundError, NotADirectoryError) as error:
        raise InitConflict("invalid_target", f"parent directory does not exist: {path.parent}") from error
    if not path.parent.is_dir():
        raise InitConflict("invalid_target", f"parent is not a directory: {path.parent}")
    if (info := lstat(path)) and (not stat.S_ISDIR(info.st_mode) or redirected_directory(path)):
        raise InitConflict("invalid_target", f"target must be a regular directory: {path}")
    return path


def entries(target, *, own_lock=False):
    if lstat(target) is None:
        return set()
    result = {path.name for path in target.iterdir()}
    if own_lock:
        result.discard(LOCK)
    elif any(name.casefold() == LOCK for name in result):
        raise InitConflict("init_busy", f"another init holds {target / LOCK}")
    for name in result:
        if name.casefold() in INPUTS | {".git"} and name != name.casefold():
            raise InitConflict("path_conflict", f"resolve the filename collision at {target / name}")
    return result


def mode_for(target, names):
    lakefiles = LAKEFILES & names
    if len(lakefiles) == 2:
        raise InitConflict("ambiguous_lakefile", "both lakefile.toml and lakefile.lean exist")
    if lakefiles:
        return "adopt"
    if names - {".git"}:
        raise InitConflict("native_init_required", f"run lake init in {target}, then rerun qatlib init")
    return "create"


def input_file(path):
    info = lstat(path)
    if info is None:
        return None
    if not stat.S_ISREG(info.st_mode) or redirected_directory(path):
        raise InitConflict("path_conflict", f"expected a regular file: {path}")
    if info.st_size > 8 * 1024 * 1024:
        raise InitConflict("path_conflict", f"init input exceeds 8 MiB: {path}")
    data = path.read_bytes()
    after = path.lstat()
    if (identity(info), info.st_mtime_ns, info.st_size) != (identity(after), after.st_mtime_ns, after.st_size):
        raise InitConflict("path_conflict", f"file changed while planning: {path}")
    return identity(info), data


def verify_git(target, writes):
    dotgit = target / ".git"
    if not (info := lstat(dotgit)):
        return
    if redirected_directory(dotgit) or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
        raise InitConflict("path_conflict", f"unsupported Git metadata at {dotgit}")
    env = read_environment(os.environ)
    env["GIT_CEILING_DIRECTORIES"] = str(target.parent)
    try:
        check = subprocess.run(
            ["git", "--literal-pathspecs", "-c", "core.fsmonitor=false", "-C", str(target),
             "ls-files", "--stage", "-z", "--", *writes],
            env=env, capture_output=True, timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise InitConflict("path_conflict", f"could not inspect the Git index at {target}") from error
    if check.returncode or check.stdout:
        raise InitConflict("path_conflict", f"Git index at {target} is unavailable or already tracks planned files")


@dataclass
class Plan:
    target: Path
    mode: str
    preset: str
    package_name: str | None
    toolchain: str | None
    prepare: bool
    target_identity: tuple | None
    parent_identity: tuple
    inputs: dict = field(default_factory=dict, repr=False)
    writes: dict[str, bytes] = field(default_factory=dict, repr=False)
    patches: list[dict] = field(default_factory=list)
    conflicts: list[dict] = field(default_factory=list)
    config_sources: list[str] = field(default_factory=list)
    qatlib_revision: str | None = None
    intended_name: str | None = None
    requested_preset: str | None = None

    def require_review(self, path, message, *, command=None):
        item = {"path": str(self.target / path), "message": message}
        if command:
            item["command"] = command
        self.conflicts.append(item)

    def files(self):
        records = {}
        for name, (_, data) in self.inputs.items():
            if name == ".git":
                continue
            path = str(self.target / name)
            records[path] = {"path": path, "operation": "preserve", "before_sha256": digest(data)}
        for name, data in self.writes.items():
            path = str(self.target / name)
            records[path] = {"path": path, "operation": "create", "after_sha256": digest(data)}
        for patch in self.patches:
            records[patch["path"]].update(operation="patch", after_sha256=patch["after_sha256"])
        return list(records.values())

    def report(self):
        files = self.files()
        result = {
            "mode": self.mode, "target": str(self.target), "preset": self.preset,
            "package_name": self.package_name, "toolchain": self.toolchain,
            "qatlib_revision": self.qatlib_revision, "config_sources": self.config_sources,
            "files": files, "patches": self.patches, "conflicts": self.conflicts,
        }
        planned = [] if self.conflicts else [
            {"path": str(self.target / name), "actor": "qatlib", "purpose": "project scaffold or configuration",
             "operation": "create"} for name in self.writes
        ]
        if self.prepare and not self.conflicts:
            planned.extend(prepare_writes(self))
        result["planned_writes"] = planned
        result["plan_digest"] = digest(json.dumps(
            {**result, "prepare": self.prepare}, sort_keys=True).encode("utf-8"))
        result["writes"] = []
        return result


def prepare_writes(plan):
    from qatlib.env import toolchain, workspace
    from qatlib.locations import pool_paths
    from qatlib.project.git import package_mirror

    env = dict(os.environ)
    slot = toolchain.elan_home(env) / "toolchains" / plan.toolchain.replace("/", "--").replace(":", "---")
    writes = [
        (slot, "elan", "install the locked Lean release if needed", f"elan toolchain install {plan.toolchain}"),
        (plan.target / ".lake", "lake", "materialize locked packages and verify a Lean import", "qatlib prepare"),
        (plan.target / ".lake/.prepare.lock", "qatlib", "coordinate worktree preparation", "qatlib prepare"),
        (plan.target / ".lake/qatlas-prepare.json", "qatlib", "record preparation", "qatlib prepare"),
        (pool_paths(env)[2], "qatlib", "coordinate local resources for the import check", "qatlib check"),
    ]
    if mirror := package_mirror(env):
        writes.append((Path(mirror).expanduser().resolve(), "git", "refresh configured dependency mirror if needed",
                       "qatlib prepare"))
    if env.get("LAKE_CACHE_DIR") != "":
        explicit = env.get("LAKE_CACHE_DIR")
        cache = ((plan.target / Path(explicit).expanduser()).resolve() if explicit else
                 workspace.official_cache({**env, "ELAN_TOOLCHAIN": plan.toolchain}))
        if cache is not None:
            writes.append((cache, "lake", "restore shared artifacts if available", "qatlib prepare"))
    return [{"path": str(path), "actor": actor, "purpose": purpose, "operation": "update",
             "conditional": True, "command": command} for path, actor, purpose, command in writes]


def read_policy(plan):
    target = plan.target
    # Match the configuration loader's fallback from the root pyproject to python/pyproject.toml.
    if "qatlib.toml" in plan.inputs:
        root, _, _ = inheritance.resolve(target, os.environ)
        inheritance.promotion_routes(root)
        metadata = inheritance.project_metadata(target)
        plan.config_sources.append("qatlib.toml")
    else:
        metadata = {}
    legacy = ["pyproject.toml"]
    if "qatlib.toml" not in plan.inputs:
        legacy.append("qatlib-env.toml")
    if not any(name in plan.inputs for name in legacy):
        legacy = ["python/pyproject.toml"]
    for name in legacy:
        if name in plan.inputs and read_layer(target / name):
            plan.config_sources.append(name)
    return metadata


def dependency_source(entry):
    if "path" in entry:
        return "path", entry["path"], None, None
    if "git" in entry:
        git = entry["git"]
        spec = {"url": git} if isinstance(git, str) else git
        if isinstance(spec, dict):
            return "git", spec.get("url"), entry.get("rev"), spec.get("subDir", entry.get("subDir"))
    elif "source" in entry:
        spec = entry["source"]
        if isinstance(spec, dict):
            if spec.get("type") == "git":
                return "git", spec.get("url"), spec.get("rev"), spec.get("subDir")
            if spec.get("type") == "path":
                return "path", spec.get("dir"), None, None
    else:
        return "registry", None, entry.get("rev"), None
    raise ValueError(f"unsupported Lake dependency source for {entry['name']}")


def locked_source_matches(target, entry, locked):
    kind, location, rev, subdir = dependency_source(entry)
    if kind == "path":
        return (locked.get("type") == "path" and isinstance(location, str)
                and isinstance(locked.get("dir"), str) and Path(location) == Path(locked["dir"]))
    if locked.get("type") != "git" or not inheritance.PIN.fullmatch(str(locked.get("rev"))):
        return False
    if kind == "git":
        origin = repository_identity(location, target)
        if not origin or origin != repository_identity(locked.get("url"), target):
            return False
        if (subdir or None) != (locked.get("subDir") or None):
            return False
    return ((not rev and kind == "registry" or (rev or "HEAD") == (locked.get("inputRev") or "HEAD"))
            and (not inheritance.PIN.fullmatch(str(rev)) or rev == locked["rev"]))


def lock_review(plan, requirements, locked, *, dsl):
    if locked is None:
        if requirements or plan.prepare or plan.requested_preset == "qatlib":
            command = UPDATE if plan.requested_preset == "qatlib" else "lake --keep-toolchain update"
            plan.require_review("lake-manifest.json", f"create and review the Lake lock with {command}", command=command)
        return
    if plan.package_name and locked.get("name") not in (None, plan.package_name, f"«{plan.package_name}»"):
        plan.require_review("lake-manifest.json", "the Lake lock names a different root package")
    if dsl:
        return
    declared = {entry["name"]: entry for entry in requirements}
    direct = {entry["name"].strip("«»"): entry for entry in locked["packages"] if not entry.get("inherited")}
    mismatches = set(declared) ^ set(direct)
    for name in declared.keys() & direct.keys():
        if not locked_source_matches(plan.target, declared[name], direct[name]):
            mismatches.add(name)
    if mismatches:
        command = UPDATE if mismatches == {"Qatlib"} else "lake --keep-toolchain update"
        plan.require_review("lake-manifest.json", "review the lock for " + ", ".join(sorted(mismatches))
                            + f" and resolve with {command}", command=command)


def require_patch(plan, text, config, previous):
    """Accept a localized edit only if its parsed TOML differs exactly as intended."""
    requirement = tomllib.loads(presets.requirement())["require"][0]
    dependencies = list(config.get("require", []))
    if previous is None:
        dependencies.append(requirement)
    else:
        update = {"rev": presets.PIN}
        if "source" in previous and "git" not in previous:
            update = {"source": previous["source"] | update}
        dependencies[dependencies.index(previous)] = previous | update
    expected = {**config, "require": dependencies}
    newline = "\r\n" if "\r\n" in text else "\n"
    candidates = []
    if previous is None:
        candidates.append(text + (newline if text.endswith(newline) else newline * 2)
                          + presets.requirement().replace("\n", newline))
        literal = "{ " + ", ".join(f"{key} = {json.dumps(value)}" for key, value in requirement.items()) + " }"
        for match in re.finditer(r'''(?m)^\s*(?:require|"require"|'require')\s*=\s*\[''', text):
            index = match.end()
            # Try either a single entry or a new final entry in an inline array.
            if len(dependencies) == 1:
                candidates.append(text[:index] + literal + text[index:])
            else:
                for end in re.finditer(r"\]", text[index:]):
                    stop = index + end.start()
                    prefix = text[:stop].rstrip()
                    comma = " " if prefix.endswith(",") else ", "
                    candidates.append(prefix + comma + literal + text[len(prefix):])
    elif dependency_source(previous)[2] is not None:
        for match in re.finditer(r'''(?:\brev\b|"rev"|'rev')[ \t]*=[ \t]*(?:"(?:[^"\\]|\\.)*"|'[^'\r\n]*')''', text):
            index = text.index("=", match.start(), match.end()) + 1
            candidates.append(text[:index] + f' "{presets.PIN}"' + text[match.end():])
    else:
        for match in re.finditer(r"""(?m)^\s*(?:\[\[\s*require\s*\]\]|\[\s*require\.source\s*\])[^\r\n]*|\{""", text):
            index = match.end()
            line = f'rev = "{presets.PIN}"'
            extra = " " + line + "," if match[0] == "{" else newline + line
            candidates.append(text[:index] + extra + text[index:])
    for after in candidates:
        try:
            if tomllib.loads(after) != expected:
                continue
        except tomllib.TOMLDecodeError:
            continue
        name = "lakefile.toml"
        diff = difflib.unified_diff(text.splitlines(keepends=True), after.splitlines(keepends=True),
                                    f"a/{name}", f"b/{name}")
        plan.patches.append({"path": str(plan.target / name), "before_sha256": digest(text.encode("utf-8")),
                             "after_sha256": digest(after.encode("utf-8")), "toolchain": plan.toolchain,
                             "diff": "".join(line if line.endswith("\n") else
                                             line + "\n\\ No newline at end of file\n" for line in diff)})
        break
    plan.require_review("lakefile.toml",
                        f"pin Qatlib to {presets.URL} at {presets.PIN}, then run {UPDATE}", command=UPDATE)


def adopt(plan):
    target = plan.target
    dsl = "lakefile.lean" in plan.inputs
    locked = lake.manifest(target, contents=plan.inputs["lake-manifest.json"][1]) if "lake-manifest.json" in plan.inputs else None
    metadata = read_policy(plan)
    config, requirements = {}, []
    if dsl:
        plan.package_name = metadata.get("package") or (locked or {}).get("name")
        if plan.package_name is not None and (not isinstance(plan.package_name, str) or not plan.package_name):
            raise ValueError("invalid Lake DSL package name in configuration or lock")
        if plan.package_name:
            plan.package_name = plan.package_name.strip("«»")
    else:
        text = plan.inputs["lakefile.toml"][1].decode("utf-8")
        config = tomllib.loads(text)
        plan.package_name = config.get("name")
        if not isinstance(plan.package_name, str) or not plan.package_name:
            raise ValueError("lakefile.toml must declare the package name")
        requirements = config.get("require", [])
        if (not isinstance(requirements, list)
                or any(not isinstance(req, dict) or not isinstance(req.get("name"), str) for req in requirements)
                or len({req["name"] for req in requirements}) != len(requirements)):
            raise ValueError("lakefile.toml has invalid or ambiguous dependencies")
        if metadata.get("package", plan.package_name) != plan.package_name:
            plan.require_review("qatlib.toml", "[project].package disagrees with lakefile.toml")
    if plan.intended_name is not None and plan.intended_name != plan.package_name:
        raise UsageError("--name cannot change the name of an existing Lake project")
    if "lean-toolchain" in plan.inputs:
        try:
            plan.toolchain = locked_toolchain(target)
        except ValueError as error:
            plan.require_review("lean-toolchain", str(error))
    else:
        plan.require_review("lean-toolchain", "declare the project's exact Lean release before running qatlib init")

    origin = repository_identity(presets.URL, target)
    direct = next((entry for entry in requirements if entry["name"].casefold() == "qatlib"), None)
    source, url, declared_pin, subdir = dependency_source(direct) if direct else (None, None, None, None)
    pinned = next((entry for entry in (locked or {}).get("packages", [])
                   if entry["name"].strip("«»").casefold() == "qatlib"), None)
    revision = pinned.get("rev") if pinned else None
    plan.qatlib_revision = revision if isinstance(revision, str) and inheritance.PIN.fullmatch(revision) else None
    pin_aligned = (pinned is not None and pinned["name"] == "Qatlib" and pinned.get("type") == "git"
                   and not pinned.get("inherited") and not pinned.get("subDir")
                   and repository_identity(pinned.get("url"), target) == origin and revision == presets.PIN)
    if plan.requested_preset == "qatlib":
        if plan.toolchain and plan.toolchain != presets.toolchain():
            plan.require_review("lean-toolchain", f"the Qatlib preset requires {presets.toolchain()}")
        if dsl:
            if not pin_aligned:
                plan.require_review("lakefile.lean", f'add or review `require Qatlib from git "{presets.URL}" @ '
                                    f'"{presets.PIN}"` in the Lake DSL, then run {UPDATE}', command=UPDATE)
        elif (direct and (direct["name"] != "Qatlib" or source != "git" or subdir
                          or repository_identity(url, target) != origin)
              or pinned and repository_identity(pinned.get("url"), target) != origin):
            plan.require_review("lakefile.toml", "Qatlib already names a dependency from a different source")
        elif direct is None or declared_pin != presets.PIN:
            require_patch(plan, text, config, direct)
        elif not pin_aligned and locked is not None:
            plan.require_review("lake-manifest.json", f"review the Qatlib lock and rerun {UPDATE}", command=UPDATE)
    lock_review(plan, requirements, locked, dsl=dsl)
    if (plan.requested_preset is None and pin_aligned and plan.toolchain == presets.toolchain()
            and (dsl or declared_pin == presets.PIN)):
        plan.preset = "qatlib"
    adopt_name = plan.package_name if dsl and inheritance.NAME.fullmatch(plan.package_name or "") else None
    if plan.prepare and dsl and not (metadata.get("package") or not plan.config_sources and adopt_name):
        plan.require_review("qatlib.toml", "declare the Lake DSL package name in [project].package")
    if not plan.config_sources and not plan.conflicts:
        plan.writes["qatlib.toml"] = presets.settings(plan.preset, package=adopt_name).encode("utf-8")


def build_plan(target, *, name=None, preset=None, prepare=False, own_lock=False):
    target = target_path(target)
    target_info = lstat(target)
    names = entries(target, own_lock=own_lock)
    mode = mode_for(target, names)
    plan = Plan(target, mode, preset or ("qatlib" if mode == "create" else "minimal"),
                None, None, prepare, identity(target_info), identity(target.parent.stat()),
                intended_name=name, requested_preset=preset)
    if ".git" in names:
        plan.inputs[".git"] = (identity((target / ".git").lstat()), b"")
    if mode == "create":
        plan.package_name = package_name(target.name if name is None else name)
        plan.toolchain = presets.toolchain()
        plan.qatlib_revision = presets.PIN if plan.preset == "qatlib" else None
        plan.writes = presets.scaffold(target, plan.package_name, plan.preset)
    else:
        inputs = names & INPUTS
        if "pyproject.toml" not in names and ("qatlib.toml" in names or "qatlib-env.toml" not in names):
            nested = target / "python"
            if redirected_directory(nested):
                raise InitConflict("path_conflict", f"redirected input directory: {nested}")
            inputs.add("python/pyproject.toml")
        for source in sorted(inputs):
            if (record := input_file(target / source)) is not None:
                plan.inputs[source] = record
        adopt(plan)
    if plan.writes and ".git" in names:
        verify_git(target, plan.writes)
    return plan
