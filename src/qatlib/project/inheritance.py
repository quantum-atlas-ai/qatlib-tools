"""Resolve explicit, revision-pinned project configuration layers."""
from __future__ import annotations

import os
from pathlib import Path, PurePosixPath
import re
import tomllib
from urllib.parse import urlsplit

from qatlib._errors import CacheError
from qatlib.project.config import PROFILE_KEYS, RESOURCE_KEYS
from qatlib.project.git import (git, local_source, matches_repository, package_candidates,
                                redirected_directory, repository_identity as canonical_url, source_roots)
from qatlib.project.lake import manifest


BUILTIN = {
    "schema": 1,
    "packages": {
        "Qatlib": {"repository": "https://github.com/quantum-atlas-ai/qatlib",
                   "cache_scope": "quantum-atlas-ai/qatlib", "provider": "lake"},
        "mathlib": {"repository": "https://github.com/leanprover-community/mathlib4",
                    "provider": "mathlib"},
    },
    "profiles": {"edit": {"jobs": 1}},
}
PACKAGE_FIELDS = {"repository", "mirror", "provider", "read_service", "cache_scope",
                  "revision_endpoint", "artifact_endpoint", "enabled"}
PROFILE_FIELDS = RESOURCE_KEYS | (PROFILE_KEYS - {"cache_key_variable"}) | {
    "build_targets", "lake_options", "cache_mode"}
PIN = re.compile(r"[0-9a-f]{40}")
NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")


def relative_path(value):
    if not isinstance(value, str) or not value or "\\" in value or ":" in value:
        raise ValueError("expected a repository-relative POSIX path")
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts:
        raise ValueError("configuration path leaves its repository")
    return path.as_posix()


def _local_config(project, env, entry, path):
    name, revision = entry["name"].strip("«»"), entry["rev"]
    roots = source_roots(project, env)
    git_options = {"env": env, "deadline": roots.deadline}
    checkout = project / ".lake/packages" / name
    if any(redirected_directory(p) for p in (project / ".lake", checkout.parent, checkout)):
        raise ValueError(f"repo:{name}: redirected dependency checkout")
    if checkout.exists():
        top = git(checkout, "rev-parse", "--show-toplevel", **git_options)
        head = git(checkout, "rev-parse", "HEAD", **git_options)
        if (top.returncode or Path(os.fsdecode(top.stdout.strip())).resolve() != checkout.resolve()
                or head.returncode or head.stdout.decode().strip() != revision):
            raise CacheError(f"repo:{name}: checkout differs from locked revision {revision}")
        candidates = [checkout]
    else:
        candidates = []
    external = [candidate for root in roots.candidates() for candidate in package_candidates(root, name)]
    if locked_url := local_source(entry.get("url"), project, resolve=False):
        external.append(locked_url)
    candidates.extend(candidate for candidate in dict.fromkeys(external)
                      if matches_repository(candidate, project, entry, **git_options))
    for candidate in dict.fromkeys(candidates):
        mode = git(candidate, "--literal-pathspecs", "ls-tree", revision, "--", path, **git_options)
        if mode.returncode or not mode.stdout.startswith((b"100644 blob ", b"100755 blob ")):
            continue
        out = git(candidate, "show", f"{revision}:{path}", **git_options)
        if not out.returncode:
            return tomllib.loads(out.stdout.decode("utf-8"))
    raise CacheError(f"repo:{name}: regular configuration {path} unavailable at locked revision {revision}")


def root_config(project):
    path = project / "qatlib.toml"
    if redirected_directory(path):
        raise ValueError("qatlib.toml must be a regular worktree file")
    return tomllib.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def controls(data):
    """Validate root-only profile selection and hook policy."""
    defaults = data.get("defaults", {})
    prepare = data.get("prepare", {})
    if not isinstance(defaults, dict) or set(defaults) - {"profile"}:
        raise ValueError("[defaults] only accepts profile")
    if not isinstance(prepare, dict) or set(prepare) - {"hook"}:
        raise ValueError("[prepare] only accepts a hook table")
    hook = prepare.get("hook", {})
    if not isinstance(hook, dict) or set(hook) - {"profile", "offline"}:
        raise ValueError("[prepare.hook] only accepts profile and offline")
    for name, table in (("defaults", defaults), ("prepare.hook", hook)):
        if "profile" in table and (not isinstance(table["profile"], str) or not NAME.fullmatch(table["profile"])):
            raise ValueError(f"[{name}].profile must be a valid profile name")
    if "offline" in hook and type(hook["offline"]) is not bool:
        raise ValueError("[prepare.hook].offline must be a boolean")
    return defaults, hook


def _entries(data, source, *, root):
    from qatlib.project.config import _validate

    allowed = {"schema", "extends", "packages", "profiles"}
    if root:
        allowed |= {"project", "promotion", "resources", "budget", *PROFILE_KEYS, "source_roots",
                    "local_pool_mib", "local_pool_cpu", "defaults", "prepare"}
    if type(data.get("schema")) is not int or data["schema"] != 1 or set(data) - allowed:
        raise ValueError(f"{source}: unsupported qatlib schema or configuration field")
    values = {}
    for section, fields in (("packages", PACKAGE_FIELDS), ("profiles", PROFILE_FIELDS)):
        groups = data.get(section, {})
        if not isinstance(groups, dict):
            raise ValueError(f"{source}: {section} must be a table")
        for name, group in groups.items():
            if not NAME.fullmatch(name) or not isinstance(group, dict) or set(group) - fields:
                raise ValueError(f"{source}: invalid {section} declaration {name}")
            if section == "profiles" and not group:
                values[section, name, ""] = None
            for key, value in group.items():
                if key in {"lake_options", "build_targets"}:
                    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
                        raise ValueError(f"{source}: {key} must be an array of strings")
                    if key == "lake_options" and any(not re.fullmatch(r"-K[\w.-]+(?:=[\w./:+-]+)?", v) for v in value):
                        raise ValueError(f"{source}: lake_options accepts Lake -K settings")
                    if key == "build_targets" and any(not v or v.startswith("-") for v in value):
                        raise ValueError(f"{source}: build targets must be Lake targets")
                elif section == "profiles" and key != "cache_mode":
                    _validate({key: value}, source)
                elif key == "cache_mode" and value not in ("restore", "local", "plan"):
                    raise ValueError(f"{source}: cache_mode must be restore, local, or plan")
                elif key == "enabled":
                    if type(value) is not bool:
                        raise ValueError(f"{source}: enabled must be a boolean")
                elif not isinstance(value, str) or not value.strip():
                    raise ValueError(f"{source}: {key} must be a nonempty string")
                elif key in {"repository", "mirror", "revision_endpoint", "artifact_endpoint"}:
                    parsed = urlsplit(value)
                    if parsed.username not in {None, "git"} or parsed.password or parsed.query or parsed.fragment:
                        raise ValueError(f"{source}: {key} must not contain credentials or URL parameters")
                values[section, name, key] = value
    return values


def resolve(project, env):
    """Return root data, selected exported fields and their revision provenance."""
    project = Path(project).resolve()
    data = root_config(project)
    if not data and not (project / "qatlib.toml").is_file():
        return {}, {}, {}
    defaults, hook = controls(data)
    entries = manifest(project)["packages"] if (project / "lake-manifest.json").is_file() else []
    packages = {}
    for entry in entries:
        name = entry["name"].strip("«»")
        if name in packages:
            raise ValueError(f"ambiguous manifest package {name}")
        packages[name] = entry
    active, resolved = set(), {}

    def visit(raw, label, identity, *, root=False):
        if identity in active:
            raise ValueError(f"qatlib inheritance cycle at {label}")
        if identity in resolved:
            return resolved[identity]
        active.add(identity)
        own = _entries(raw, label, root=root)
        parents = raw.get("extends", [])
        if not isinstance(parents, list) or not all(isinstance(ref, str) for ref in parents):
            raise ValueError(f"{label}: extends must be an array of references")
        inherited, provenance, conflicts = {}, {}, set()
        for ref in parents:
            if ref == "builtin:qatlib":
                child, sources = visit(BUILTIN, "builtin:qatlib@1", ("builtin", 1))
            else:
                match = re.fullmatch(r"repo:([\w.-]+)#(.+)", ref)
                entry = packages.get(match[1]) if match else None
                if (entry is None or entry.get("type", "git") != "git" or entry.get("subDir")
                        or not PIN.fullmatch(str(entry.get("rev", "")))):
                    raise ValueError(f"{label}: inheritance requires a locked Git package")
                name, pinned_path = match[1], relative_path(match[2])
                revision = entry["rev"]
                key = (canonical_url(entry.get("url"), project) or name, revision, pinned_path)
                source = f"repo:{name}@{revision}#{pinned_path}"
                parent = {} if key in active or key in resolved else _local_config(project, env, entry, pinned_path)
                child, sources = visit(parent, source, key)
            for key, value in child.items():
                if key[0] == "packages" and key in inherited and inherited[key] != value:
                    conflicts.add(key)
                inherited[key], provenance[key] = value, sources[key]
        if unresolved := sorted(conflicts - own.keys()):
            raise ValueError(f"{label}: conflicting inheritance for " + ", ".join(".".join(k) for k in unresolved))
        inherited.update(own)
        provenance.update(dict.fromkeys(own, label))
        active.remove(identity)
        resolved[identity] = inherited, provenance
        return resolved[identity]

    values, provenance = visit(data, "qatlib.toml", ("root", project), root=True)
    for settings in (defaults, hook):
        if "profile" in settings and not has_profile(values, settings["profile"]):
            raise ValueError(f"unknown qatlib profile {settings['profile']!r}")
    return data, values, {".".join(key): source for key, source in provenance.items() if key[-1]}


def group(values, section, name):
    return {key: value for (kind, owner, key), value in values.items() if key and (kind, owner) == (section, name)}


def has_profile(values, name):
    return any(section == "profiles" and owner == name for section, owner, _ in values)


def promotion_routes(data):
    promotion = data.get("promotion", {})
    if not isinstance(promotion, dict) or set(promotion) - {"routes"}:
        raise ValueError("promotion must contain a routes table")
    routes = promotion.get("routes", {})
    if not isinstance(routes, dict):
        raise ValueError("promotion.routes must be a table")
    for name, route in routes.items():
        if (not NAME.fullmatch(name) or not isinstance(route, dict)
                or set(route) - {"destination", "base", "source_roots"}):
            raise ValueError(f"invalid promotion route {name}")
        for key in ("destination", "base"):
            if not isinstance(route.get(key), str) or not route[key].strip():
                raise ValueError(f"promotion route {name} requires {key}")
        destination = urlsplit(route["destination"])
        if destination.password or destination.username not in {None, "git"} or destination.query or destination.fragment:
            raise ValueError(f"promotion route {name} must use a credential-free destination")
        roots = route.get("source_roots", [])
        if not isinstance(roots, list):
            raise ValueError(f"promotion route {name} source_roots must be an array")
        for relative in roots:
            relative_path(relative)
    return routes


def project_metadata(project):
    path = project / "qatlib.toml"
    if not path.is_file():
        return {}
    values = tomllib.loads(path.read_text(encoding="utf-8")).get("project", {})
    if not isinstance(values, dict) or set(values) - {"package", "source_roots", "targets", "inputs"}:
        raise ValueError("invalid [project] metadata in qatlib.toml")
    if "package" in values and not NAME.fullmatch(str(values["package"])):
        raise ValueError("invalid [project] package name")
    for key in ("source_roots", "targets", "inputs"):
        if key in values:
            if not isinstance(values[key], list) or not all(isinstance(v, str) and v for v in values[key]):
                raise ValueError(f"[project].{key} must be an array of strings")
            if key != "targets":
                for value in values[key]:
                    relative_path(value)
            elif any(not value or value.startswith("-") for value in values[key]):
                raise ValueError("[project].targets must be Lake targets")
    return values
