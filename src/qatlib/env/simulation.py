"""Plan and verify a promotion in private Lake workspaces."""
from __future__ import annotations

from dataclasses import dataclass, field, replace
import hashlib
import json
import os
from pathlib import Path
import posixpath
import re
import stat
import subprocess
import sys
import time
import tomllib
import uuid
from urllib.parse import urlsplit

from qatlib.env import admission, budget, offline, resources, smoke, supervisor, toolchain, workspace
from qatlib.lean import declarations, source as lean_source
from qatlib.locations import pool_paths, qatlib_home
from qatlib.project import git as project_git


SCHEMA = "qatlib.promotion-simulation/v1"
MAX_TIMEOUT = 86400
REV = re.compile(r"[0-9a-f]{40}")
SHA = re.compile(r"[0-9a-f]{64}")
NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
SYMLINK_MODE = "120000"
PROTECTED_LINK_PARTS = {".git", ".lake", "lean-toolchain", "lakefile.toml", "lakefile.lean",
                        "lake-manifest.json", "package-overrides.json"}
STAGES = ("preflight", "snapshot", "overlay", "retire", "dependencies", "conflicts",
          "upstream_build", "downstream_build", "interface", "axioms", "extra_gates", "cleanup")


class SimulationError(ValueError):
    def __init__(self, category, detail, code=1, **fields):
        super().__init__(detail)
        self.category = category
        self.code = code
        self.fields = fields


def _invalid(detail):
    raise SimulationError("invalid_plan", detail, 2)


def _graph(detail, **fields):
    raise SimulationError("candidate_graph_unresolved", detail, 69, **fields)


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _json(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False).encode("utf-8")


def _decode(data):
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("duplicate JSON key")
        return result

    def constant(value):
        raise ValueError(f"invalid JSON number: {value}")

    return json.loads(data.decode("utf-8"), object_pairs_hook=unique, parse_constant=constant)


def _object(value, required, optional=(), *, label):
    if not isinstance(value, dict) or not set(required) <= value.keys() or value.keys() - set(required) - set(optional):
        _invalid(f"unexpected or missing fields in {label}")
    return value


def _array(value, label, *, required=False):
    if not isinstance(value, list) or (required and not value):
        _invalid(f"expected {'a nonempty' if required else 'an'} array for {label}")
    return value


def _string(value, label):
    if not isinstance(value, str) or not value.strip() or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in value):
        _invalid(f"invalid {label}")
    return value


def _match(value, pattern, label):
    if not pattern.fullmatch(_string(value, label)):
        _invalid(f"invalid {label}: {value}")
    return value


def _path(value, *, root=False):
    value = _string(value, "relative path")
    if root and value == ".":
        return value
    for part in value.split("/"):
        if (part in {"", ".", ".."} or part.casefold() in {".git", ".lake"}
                or part.endswith((" ", ".")) or re.search(r'[\\:<>|?*"~]', part)
                or re.fullmatch(r"CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³]", part.split(".")[0], re.I)):
            _invalid(f"unsafe repository path: {value}")
    return value


def _inventory_paths(paths):
    seen = {}
    files = set()
    directories = set()
    for path in paths:
        parts = path.split("/")
        for i in range(1, len(parts) + 1):
            prefix = "/".join(parts[:i])
            key = prefix.casefold()
            if seen.setdefault(key, prefix) != prefix:
                _invalid(f"case-insensitive path collision: {path}")
            if i == len(parts):
                if key in files or key in directories:
                    _invalid(f"duplicate or overlapping file path: {path}")
                files.add(key)
            else:
                if key in files:
                    _invalid(f"file used as directory: {path}")
                directories.add(key)


def _unique(values, label):
    if len(set(values)) != len(values):
        _invalid(f"duplicate {label}")
    return values


def _at(root, path):
    return path if root == "." else f"{root}/{path}" if path != "." else root


def _within(path, root):
    return root == "." or path == root or path.startswith(root + "/")


def _input_path(base, value):
    path = Path(os.path.abspath(base / _string(value, "input path")))
    if str(path).replace("\\", "/").startswith("//") or path.resolve() != path:
        _invalid(f"redirected or non-local input: {path.name}")
    return path


def _regular(path, expected_mode=None):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or project_git.redirected_directory(path) or path.resolve() != path):
        raise SimulationError("source_mismatch", f"not a regular file: {path.name}")
    if expected_mode is not None and os.name != "nt" and bool(info.st_mode & 0o111) != (expected_mode == "100755"):
        raise SimulationError("source_mismatch", f"file mode drift: {path.name}")
    return path.read_bytes()


def _input_bytes(base, spec, *, optional=(), label):
    _object(spec, ("path", "sha256"), optional, label=label)
    path = _input_path(base, spec["path"])
    if _sha(data := _regular(path)) != _match(spec["sha256"], SHA, f"{label} SHA-256"):
        raise SimulationError("source_mismatch", f"SHA-256 mismatch for {label}: {path.name}")
    return data


def _remaining(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise subprocess.TimeoutExpired("promotion simulation", 0)
    return remaining


@dataclass(frozen=True)
class SimulationContext:
    base_dir: Path = field(default_factory=Path.cwd)
    env: dict = field(default_factory=lambda: dict(os.environ))
    allow_local_heavy: bool = False
    wait_admission: float | None = None
    require_process_isolation: bool = False


def _host_env(env):
    keys = {"PATH", "HOME", "USERPROFILE", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "ELAN_HOME",
            "QATLIB_REAL_SYSROOT", "QATLIB_REAL_LEAN", "XDG_STATE_HOME", "XDG_CACHE_HOME", "QATLIB_HOME",
            "QATLIB_POOL_WAIT_TIMEOUT", "QATLIB_USE_SYSTEMD_SCOPE", "QATLIB_PKG_MIRROR", "QATLIB_SOURCE_ROOT"}
    keys.update(key for names in resources.ENV_KEYS.values() for key in names)
    return {k: v for k, v in env.items() if k.upper() in keys}


def _git(repo, env, deadline, *args, data=None, transfer=False):
    child = offline.git_environment(_host_env(env)) if transfer else project_git.read_environment(_host_env(env))
    child["GIT_CEILING_DIRECTORIES"] = str(repo.parent)
    cmd = ["git", "-c", "core.fsmonitor=false", "-c", "core.autocrlf=false", "-C", str(repo), *args]
    outcome = subprocess.run(cmd, input=data, capture_output=True, env=child, timeout=_remaining(deadline))
    if outcome.returncode or (args[0] == "cat-file" and outcome.stderr) or b" is ambiguous" in outcome.stderr:
        raise SimulationError("source_unavailable", f"local Git {args[0]} failed for {repo.name}", 69)
    return outcome.stdout


@dataclass(frozen=True)
class GitSymlink:
    target: str
    directory: bool

    def filesystem_target(self):
        # Keep the Git blob intact for the inventory, but use native NTFS separators.
        return self.target.replace("/", "\\") if os.name == "nt" else self.target


@dataclass(frozen=True)
class Tree:
    root: Path
    entries: dict[str, tuple[str, str]]
    commit: str | None = None
    tree: str | None = None
    symlinks: dict[str, GitSymlink] = field(default_factory=dict)

    def identity(self):
        inventory = self.tree or _sha(_json(self.entries))
        if self.symlinks:
            inventory = _sha(_json({"git_tree": self.tree, "symlinks": {
                path: [SYMLINK_MODE, _sha(link.target.encode("utf-8"))] for path, link in self.symlinks.items()}}))
        return {"repo_id": _sha(os.fsencode(self.root)), "input_commit": self.commit, "input_tree": self.tree,
                "inventory_digest": inventory}

    def read(self, path, context, deadline):
        mode, digest = self.entries[path]
        if self.commit:
            return _git(self.root, context.env, deadline, "cat-file", "blob", digest)
        if _sha(data := _regular(self.root / path, mode)) != digest:
            raise SimulationError("source_mismatch", f"snapshot content drift: {path}")
        return data


def _unsafe_link(path, reason):
    raise SimulationError("source_mismatch", f"unsafe Git symlink {path!r}: {reason}", path=path)


def _link_destination(path, target, directories):
    if target.startswith(("/", "\\")) or re.match(r"[A-Za-z]:", target):
        _unsafe_link(path, "absolute or drive-relative target")
    if not target:
        _unsafe_link(path, "empty target")
    parent = posixpath.dirname(path)
    destination = posixpath.normpath(posixpath.join(parent, target))
    if destination == ".." or destination.startswith("../"):
        _unsafe_link(path, "target escapes the repository root")
    parts = parent.split("/") if parent else []
    for part in target.split("/"):
        if part == "..":
            # Lexical containment alone is insufficient when '..' follows a redirect.
            if "/".join(parts) not in directories:
                _unsafe_link(path, "target backtracks through a path without a tracked directory")
            parts.pop()
        elif part not in ("", "."):
            try:
                _path(part)
            except SimulationError:
                _unsafe_link(path, f"unsafe target component {part!r}")
            parts.append(part)
    return destination


def _git_symlinks(entries, read_blob):
    links = {path: oid for path, (mode, oid) in entries.items() if mode == SYMLINK_MODE}
    if not links:
        return {}
    directories = set()
    for path in entries:
        parent = posixpath.dirname(path)
        while parent and parent not in directories:
            directories.add(parent)
            parent = posixpath.dirname(parent)
    targets, destinations = {}, {}
    for path, oid in links.items():
        try:
            target = read_blob(oid).decode("utf-8")
        except UnicodeDecodeError:
            _unsafe_link(path, "target is not UTF-8")
        destinations[path.casefold()] = _link_destination(path, target, directories).casefold()
        targets[path] = target
    directory_names = {".", *(path.casefold() for path in directories)}

    def target_is_directory(path):
        # Windows needs a link type even when the target link has not been created yet.
        for _ in range(40):
            if path in directory_names:
                return True
            prefix = ""
            for part in path.split("/"):
                prefix = posixpath.join(prefix, part)
                if prefix in destinations:
                    path = posixpath.normpath(posixpath.join(destinations[prefix], path[len(prefix) + 1:]))
                    break
            else:
                return False
        return False

    return {path: GitSymlink(target, target.endswith("/") or target_is_directory(destinations[path.casefold()]))
            for path, target in targets.items()}


def _git_tree(repo, ref, expected, context, deadline):
    def get(*args):
        return _git(repo, context.env, deadline, *args)

    git_dir = Path(os.fsdecode(get("rev-parse", "--absolute-git-dir").rstrip(b"\n\r")))
    common = Path(os.fsdecode(get("rev-parse", "--path-format=absolute", "--git-common-dir").rstrip(b"\n\r")))
    bare = get("rev-parse", "--is-bare-repository").strip() == b"true"
    top = git_dir if bare else Path(os.fsdecode(get("rev-parse", "--show-toplevel").rstrip(b"\n\r")))
    if top != repo:
        _invalid("Git source must be a repository root")
    keys = get("config", "--local", "--no-includes", "--name-only", "--list").decode().lower().splitlines()
    objects = common / "objects"
    if (any(p.resolve() != p or project_git.redirected_directory(p) for p in (git_dir, common, common / "config", objects))
            or any(k.startswith(("include.", "includeif.", "extensions.partialclone")) or k.endswith(".promisor") for k in keys)
            or (common / "info/grafts").exists() or get("rev-parse", "--is-shallow-repository").strip() != b"false"
            or offline._object_store_problem(objects, deadline)):
        raise SimulationError("source_unavailable", f"unsupported Git object layout for {repo.name}", 69)
    if ref != "HEAD" and (ref.startswith("-") or not re.fullmatch(r"[A-Za-z0-9_./-]+", ref)):
        _invalid("Git ref must name a local ref or an object ID")
    commit = get("rev-parse", "--verify", "--end-of-options", ref + "^{commit}").decode().strip()
    if not REV.fullmatch(commit):
        raise SimulationError("source_unavailable", "simulation requires SHA-1 Git objects", 69)
    if expected is not None and expected != commit:
        raise SimulationError("source_mismatch", f"expected commit {expected}, resolved {commit}")
    tree = get("rev-parse", commit + "^{tree}").decode().strip()
    objects = get("rev-list", "--objects", "--no-object-names", "--missing=print", "--no-walk", commit)
    if any(line.startswith(b"?") for line in objects.splitlines()):
        raise SimulationError("source_unavailable", f"missing objects for {commit}", 69)
    entries = {}
    for record in get("ls-tree", "-rz", "--full-tree", commit).split(b"\0"):
        if not record:
            continue
        fields, name = record.split(b"\t", 1)
        mode, kind, oid = fields.decode().split()
        if kind != "blob" or mode not in {"100644", "100755", SYMLINK_MODE}:
            raise SimulationError("source_mismatch", f"unsupported Git entry: {os.fsdecode(name)}")
        path = name.decode("utf-8")
        if mode == SYMLINK_MODE and any(part.casefold() in PROTECTED_LINK_PARTS for part in path.split("/")):
            _unsafe_link(path, "link occupies a protected Git or Lake path")
        if path in entries:
            _invalid(f"duplicate file path: {path}")
        entries[_path(path)] = mode, oid
    _inventory_paths(entries)
    links = _git_symlinks(entries, lambda oid: get("cat-file", "blob", oid))
    return Tree(repo, entries, commit, tree, links)


def _snapshot_paths(root, deadline):
    if not root.is_dir() or root.resolve() != root or project_git.redirected_directory(root):
        raise SimulationError("source_mismatch", "snapshot directory is missing or redirected")
    paths = set()
    pending = [root]
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                _remaining(deadline)
                path = Path(entry.path)
                rel = _path(path.relative_to(root).as_posix())
                if project_git.redirected_directory(path):
                    raise SimulationError("source_mismatch", f"redirected snapshot entry: {rel}")
                if entry.is_dir(follow_symlinks=False):
                    pending.append(path)
                elif entry.is_file(follow_symlinks=False):
                    paths.add(rel)
                else:
                    raise SimulationError("source_mismatch", f"non-regular snapshot entry: {rel}")
    return paths


def _verify_snapshot(tree, context, deadline):
    if _snapshot_paths(tree.root, deadline) != tree.entries.keys():
        raise SimulationError("source_mismatch", "snapshot inventory does not cover the exact file set")
    for path in tree.entries:
        tree.read(path, context, deadline)


def _source(spec, context, deadline, *, snapshot=True):
    if not isinstance(spec, dict):
        _invalid("expected a source object")
    if spec.get("kind") == "git":
        _object(spec, ("kind", "repo"), ("ref", "expect_commit"), label="Git source")
        expected = _match(spec["expect_commit"], REV, "expected commit") if "expect_commit" in spec else None
        return _git_tree(_input_path(context.base_dir, spec["repo"]), _string(spec.get("ref", "HEAD"), "Git ref"),
                         expected, context, deadline)
    if spec.get("kind") != "snapshot" or not snapshot:
        _invalid("unsupported source kind")
    _object(spec, ("kind", "dir", "inventory"), label="snapshot source")
    inventory = spec["inventory"]
    try:
        if isinstance(inventory, str):
            inventory = _decode(_regular(_input_path(context.base_dir, inventory)))
        elif isinstance(inventory, dict) and "path" in inventory:
            inventory = _decode(_input_bytes(context.base_dir, inventory, label="snapshot inventory"))
    except (UnicodeError, ValueError) as error:
        if isinstance(error, SimulationError):
            raise
        _invalid(f"invalid snapshot inventory: {error}")
    if isinstance(inventory, dict):
        _object(inventory, ("files",), ("schema",), label="snapshot inventory")
        if type(inventory.get("schema", 1)) is not int or inventory.get("schema", 1) != 1:
            _invalid("unsupported snapshot inventory schema")
        inventory = inventory["files"]
    entries = {}
    paths = []
    for row in _array(inventory, "snapshot inventory", required=True):
        _object(row, ("path", "mode", "sha256"), label="snapshot file")
        path = _path(row["path"])
        paths.append(path)
        mode = row["mode"]
        if mode in (0o100644, 0o644, "0644", "644"):
            mode = "100644"
        if mode in (0o100755, 0o755, "0755", "755"):
            mode = "100755"
        if mode not in ("100644", "100755"):
            _invalid(f"unsupported snapshot mode: {path}")
        entries[path] = mode, _match(row["sha256"], SHA, "snapshot SHA-256")
    _inventory_paths(paths)
    tree = Tree(_input_path(context.base_dir, spec["dir"]), entries)
    _verify_snapshot(tree, context, deadline)
    return tree


@dataclass
class View:
    tree: Tree
    edits: dict[str, tuple[str, bytes] | None] = field(default_factory=dict)

    def paths(self):
        return {**dict.fromkeys(self.tree.entries), **dict.fromkeys(self.edits)}.keys() - {
            path for path, value in self.edits.items() if value is None}

    def require_regular_path(self, path):
        for link in self.tree.symlinks:
            if _within(path.casefold(), link.casefold()):
                _unsafe_link(link, f"a regular file is required at {path!r}")

    def get(self, path, context, deadline):
        self.require_regular_path(path)
        if path in self.edits:
            return self.edits[path]
        if path in self.tree.entries:
            return self.tree.entries[path][0], self.tree.read(path, context, deadline)
        return None

    def content(self, path, context, deadline):
        entry = self.get(path, context, deadline)
        if entry is None:
            raise SimulationError("source_mismatch", f"missing source file: {path}")
        return entry[1]

    def digest(self):
        return _sha(_json({"base": self.tree.identity()["inventory_digest"], "edits": {
            path: [entry[0], _sha(entry[1])] if entry is not None else None
            for path, entry in self.edits.items()}}))


def _lines(data):
    lines = data.split(b"\n")
    return [line + b"\n" for line in lines[:-1]] + ([lines[-1]] if lines[-1] else [])


HUNK = re.compile(rb"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@[^\n]*\n?")


def _apply_hunks(path, old, lines):
    source = _lines(old)
    cursor = i = 0
    result = []
    while i < len(lines):
        hunk = HUNK.fullmatch(lines[i])
        if not hunk:
            _invalid(f"invalid unified diff hunk: {path}")
        start, count, new_start, new_count = (int(n) if n is not None else 1 for n in hunk.groups())
        offset = start - int(count > 0)
        if not cursor <= offset <= len(source):
            raise SimulationError("source_mismatch", f"patch hunk offset differs: {path}")
        result.extend(source[cursor:offset])
        if len(result) != new_start - int(new_count > 0):
            _invalid(f"invalid target hunk offset: {path}")
        cursor = offset
        i += 1
        added = removed = 0
        while i < len(lines) and not lines[i].startswith(b"@@ "):
            sign, line = lines[i][:1], lines[i][1:]
            if sign not in (b" ", b"-", b"+"):
                _invalid(f"invalid unified diff line: {path}")
            i += 1
            if i < len(lines) and lines[i].rstrip(b"\n") == b"\\ No newline at end of file":
                line = line.removesuffix(b"\n")
                i += 1
            if sign != b"+":
                if cursor >= len(source) or source[cursor] != line:
                    raise SimulationError("source_mismatch", f"patch preimage differs: {path}")
                cursor += 1
                removed += 1
            if sign != b"-":
                result.append(line)
                added += 1
        if (removed, added) != (count, new_count):
            _invalid(f"invalid unified diff hunk length: {path}")
    return b"".join([*result, *source[cursor:]])


def _patch(view, data, context, deadline):
    """Apply reviewed Git unified diffs in memory, with exact preimages and no fuzz."""
    records = []
    for line in _lines(data):
        if line.startswith(b"diff --git "):
            records.append([line])
        elif not records:
            _invalid("patch must be a Git unified diff")
        else:
            records[-1].append(line)
    if not records:
        _invalid("empty patch")
    edits = {}
    for first, *lines in records:
        _remaining(deadline)
        # A plain Git diff may include spaces in a filename. Rename/copy and
        # quoted paths have different headers and are rejected explicitly.
        header = re.fullmatch(rb"diff --git a/(.+) b/\1\n", first)
        if not header:
            _invalid("patch must use identical unquoted a/ and b/ paths")
        path = _path(header[1].decode("utf-8"))
        if path in edits:
            _invalid(f"duplicate patch file: {path}")
        original = view.get(path, context, deadline)
        mode, before = original or ("100644", b"")
        previous_mode = mode
        creating = deleting = False
        for index, line in enumerate(lines):
            if line.startswith(b"index "):
                if not re.fullmatch(rb"index [0-9a-f]+\.\.[0-9a-f]+(?: 100(?:644|755))?\n", line):
                    _invalid(f"invalid patch index: {path}")
                continue
            mode_row = re.fullmatch(rb"(new file|deleted file|old|new) mode (100(?:644|755))\n", line)
            if mode_row:
                kind, value = mode_row[1], mode_row[2].decode()
                creating |= kind == b"new file"
                deleting |= kind == b"deleted file"
                if kind in (b"old", b"deleted file") and mode != value:
                    raise SimulationError("source_mismatch", f"patch preimage mode differs: {path}")
                if kind in (b"new", b"new file"):
                    mode = value
                continue
            expected = [b"--- " + (b"/dev/null" if creating else b"a/" + header[1]),
                        b"+++ " + (b"/dev/null" if deleting else b"b/" + header[1])]
            if [item.rstrip(b"\t\n") for item in lines[index:index + 2]] != expected or len(lines) <= index + 2:
                _invalid(f"unsupported patch record: {path}")
            after = _apply_hunks(path, before, lines[index + 2:])
            break
        else:
            after = before
        if creating == (original is not None) or (deleting and after):
            raise SimulationError("source_mismatch", f"patch file presence differs: {path}")
        if not (creating or deleting or mode != previous_mode or after != before):
            _invalid(f"patch does not change {path}")
        edits[path] = None if deleting else (mode, after)
    _inventory_paths(edits)
    _inventory_paths(View(view.tree, {**view.edits, **edits}).paths())
    return edits


def _targets(values, label):
    pattern = re.compile(r"[+@]?[\w'][\w'.@/+:-]*")
    targets = [_match(value, pattern, "Lake target") for value in _array(values, label, required=True)]
    for target in targets:
        if any(part in {"", ".", ".."} for part in target.split(":", 1)[0].split("/")):
            _invalid(f"unsafe Lake target: {target}")
    return _unique(targets, label)


def _gate(row, *, extra=False):
    required = ("package_side", "driver", "targets")
    _object(row, (*required, "sha256") if extra else required, ("path", "sha256") if not extra else ("path",),
            label="extra gate" if extra else "axiom audit")
    if row["package_side"] not in ("upstream", "downstream"):
        _invalid("gate requires a valid package_side")
    drivers = ("test", "lint", "lean") if extra else ("test", "lean")
    if row["driver"] not in drivers:
        _invalid("unsupported gate driver")
    targets = _targets(row["targets"], "gate targets")
    if "path" in row:
        _path(row["path"])
    if "sha256" in row:
        _match(row["sha256"], SHA, "gate SHA-256")
    if row["driver"] == "lean" and not {"path", "sha256"} <= row.keys():
        _invalid("Lean audit requires a reviewed path and SHA-256")
    if row["driver"] == "lean" and not row["path"].endswith(".lean"):
        _invalid("Lean gate path must be a .lean file")
    return {**row, "targets": targets}


def _verification(spec):
    _object(spec, ("upstream_targets", "downstream_targets", "probes", "conflict_roots", "axiom_audit"),
            ("extra_gates", "timeout_seconds", "cache_policy", "artifact_policy", "conflict_exceptions"), label="verification")
    roots = []
    for row in _array(spec["conflict_roots"], "conflict roots", required=True):
        _object(row, ("local", "upstream"), label="conflict root pair")
        roots.append({side: _path(row[side], root=True) for side in ("local", "upstream")})
    _unique([(row["local"], row["upstream"]) for row in roots], "conflict root pair")
    exceptions = []
    for row in _array(spec.get("conflict_exceptions", []), "conflict exceptions"):
        _object(row, ("local", "upstream", "category", "terminals", "reason"), label="syntax conflict exception")
        exceptions.append({"local": _path(row["local"]), "upstream": _path(row["upstream"]),
                           "category": _match(row["category"], NAME, "syntax category"),
                           "terminals": [_string(t, "syntax terminal") for t in _array(row["terminals"], "terminals", required=True)],
                           "reason": _string(row["reason"], "conflict exception reason")})
    _unique([_syntax_exception_key(row) for row in exceptions], "syntax conflict exception")
    timeout = spec.get("timeout_seconds", 1800)
    if type(timeout) not in (int, float) or not 0 < timeout <= MAX_TIMEOUT:
        _invalid(f"timeout_seconds must be positive and at most {MAX_TIMEOUT}")
    cache = spec.get("cache_policy", "local")
    artifact = spec.get("artifact_policy", "rebuild_candidate")
    if cache not in ("local", "public_read") or artifact not in ("rebuild_candidate", "allow_verified_reuse"):
        _invalid("invalid cache or artifact policy")
    audits = spec["axiom_audit"]
    if isinstance(audits, dict):
        audits = [audits]
    probes = _unique([_path(path) for path in _array(spec["probes"], "probes", required=True)], "probe")
    if any(not path.endswith(".lean") for path in probes):
        _invalid("probes must be .lean files")
    return {"upstream_targets": _targets(spec["upstream_targets"], "upstream targets"),
            "downstream_targets": _targets(spec["downstream_targets"], "downstream targets"),
            "probes": probes, "conflict_roots": roots, "conflict_exceptions": exceptions, "timeout_seconds": timeout,
            "cache_policy": cache, "artifact_policy": artifact,
            "axiom_audit": [_gate(row) for row in _array(audits, "axiom audits", required=True)],
            "extra_gates": [_gate(row, extra=True) for row in _array(spec.get("extra_gates", []), "extra gates")]}


@dataclass
class Project:
    view: View
    subdir: str
    name: str
    config_file: str
    manifest_file: str | None
    toolchain: str
    config: dict | None
    lock: dict
    lock_bytes: bytes | None

    def content(self, path, context, deadline):
        return self.view.content(_at(self.subdir, path), context, deadline)

    def paths(self):
        return {path if self.subdir == "." else path[len(self.subdir) + 1:]
                for path in self.view.paths() if _within(path, self.subdir) and path != self.subdir
                and path not in self.view.tree.symlinks}

    def identity(self):
        return {**self.view.tree.identity(), "effective_source_digest": self.view.digest(),
                "project_subdir": self.subdir, "toolchain": self.toolchain, "package": self.name}


def _lock(data, root):
    try:
        manifest = _decode(data)
        if (not isinstance(manifest, dict) or not isinstance(manifest.get("packages"), list)
                or manifest.get("packagesDir", ".lake/packages") != ".lake/packages"
                or not re.fullmatch(r"1\.\d+\.\d+", str(manifest.get("version", manifest.get("schemaVersion"))))):
            _graph("expected a native Lake 1.x manifest with private .lake/packages")
        result = {}
        folded = set()
        for row in manifest["packages"]:
            if not isinstance(row, dict) or not {"name", "type", "rev", "url", "inherited"} <= row.keys():
                _graph("invalid Lake package entry")
            name = _match(row["name"].strip("«»") if isinstance(row["name"], str) else None, NAME, "package name")
            _path(name)
            if name.casefold() in folded:
                _graph(f"ambiguous Lake package name: {name}", package=name)
            folded.add(name.casefold())
            identity = project_git.repository_identity(row["url"], root)
            if (row["type"] != "git" or not isinstance(row["rev"], str) or not REV.fullmatch(row["rev"])
                    or identity is None or type(row["inherited"]) is not bool):
                _graph(f"package {name} has no exact, verifiable Git pin", package=name)
            parsed_url = urlsplit(row["url"]) if "://" in row["url"] else None
            if parsed_url and (parsed_url.password or parsed_url.scheme in {"http", "https"} and parsed_url.username):
                _graph(f"package {name} has embedded Git credentials", package=name)
            scope = row.get("scope", "")
            if not isinstance(scope, str) or (scope and not NAME.fullmatch(scope)):
                _graph(f"invalid package scope: {name}", package=name)
            subdir = _path(row.get("subDir") or ".", root=True)
            config = _path(row.get("configFile", "lakefile.lean"))
            manifest_file = row.get("manifestFile", "lake-manifest.json")
            if manifest_file is not None:
                _path(manifest_file)
            input_rev = row.get("inputRev")
            if input_rev is not None:
                _string(input_rev, "manifest input revision")
            url = str(identity[1]) if identity[0] == "local" else row["url"]
            result[name] = {"name": row["name"], "type": "git", "url": url, "rev": row["rev"], "scope": scope,
                            "subDir": None if subdir == "." else subdir, "configFile": config,
                            "manifestFile": manifest_file, "inherited": row["inherited"], "inputRev": input_rev}
        return result
    except (ValueError, UnicodeError, TypeError) as error:
        if isinstance(error, SimulationError) and error.code == 69:
            raise
        _graph(f"invalid Lake manifest: {error}")


def _pin(entry, root):
    if entry is None:
        return None
    origin = project_git.repository_identity(entry["url"], root)
    if origin[0] == "local":
        origin = ("local", _sha(os.fsencode(origin[1])))
    return {"origin": list(origin), **{key: entry[key] for key in
            ("rev", "scope", "subDir", "configFile", "manifestFile", "inherited", "inputRev")}}


def _same_pin(left, right, root):
    def effective(entry):
        pin = _pin(entry, root)
        if pin:
            for key in ("inherited", "inputRev"):
                pin.pop(key)
        return pin
    return effective(left) == effective(right)


def _direct(lock):
    return {name for name, entry in lock.items() if not entry["inherited"]}


def _project(view, subdir, context, deadline, *, inherited_toolchain=None, config_file=None,
             manifest_file="lake-manifest.json"):
    paths = view.paths()
    root = view.tree.root / subdir

    def get(path):
        return view.content(_at(subdir, path), context, deadline)

    configs = [name for name in ("lakefile.lean", "lakefile.toml") if _at(subdir, name) in paths]
    if config_file is None:
        if len(configs) != 1:
            _graph("expected one Lake project configuration")
        config_file = configs[0]
    if config_file not in ("lakefile.toml", "lakefile.lean") and not config_file.endswith((".lean", ".toml")):
        _graph("unsupported Lake configuration filename")
    try:
        raw = get(config_file).decode("utf-8")
        if config_file.endswith(".toml"):
            config = tomllib.loads(raw)
            name = _match(config.get("name"), NAME, "Lake project name")
            for key, default in (("buildDir", ".lake/build"), ("packagesDir", ".lake/packages")):
                if config.get(key, default) != default:
                    _graph(f"{name} must use its private default {key}")
            for field in ("leanLibDir", "nativeLibDir", "binDir", "irDir", "srcDir"):
                if field in config:
                    _path(config[field], root=True)
            for section in ("lean_lib", "lean_exe"):
                entries = config.get(section, [])
                if not isinstance(entries, list) or any(not isinstance(item, dict) for item in entries):
                    _graph(f"invalid {section} configuration for {name}")
                for item in entries:
                    if "srcDir" in item:
                        _path(item["srcDir"], root=True)
        else:
            # Lean DSL is evaluated only by the private runner. Its package
            # name and direct edges still need a frozen, checkable contract.
            config = None
            packages = re.findall(r"(?m)^\s*package\s+«?([A-Za-z0-9_][A-Za-z0-9_.-]*)»?(?=\s|$)",
                                  lean_source.mask_comments(raw, preserve_escaped_identifiers=True))
            if len(packages) != 1:
                _graph("cannot establish one Lake DSL package identity")
            name = packages[0]
        tool = get("lean-toolchain").decode().strip() if _at(subdir, "lean-toolchain") in paths else inherited_toolchain
        if not tool or not re.fullmatch(r"leanprover/lean4:v4\.\d+\.\d+(?:-[A-Za-z0-9.-]+)?", tool):
            raise SimulationError("toolchain_missing", f"{name} needs a pinned Lean release", 78)
        if manifest_file:
            view.require_regular_path(_at(subdir, manifest_file))
        data = get(manifest_file) if manifest_file and _at(subdir, manifest_file) in paths else None
        lock = _lock(data, root) if data is not None else {}
        if data is None and (config is None or config.get("require")):
            _graph(f"{name} is missing a locked dependency graph")
        if config is not None:
            requirements = config.get("require", [])
            names = [r["name"] for r in requirements]
            if len(names) != len(set(names)) or set(names) != _direct(lock):
                _graph(f"{name} has ambiguous or unlocked direct Lake dependencies")
            for requirement in requirements:
                entry = lock[requirement["name"]]
                if ("path" in requirement or "git" in requirement
                        and project_git.repository_identity(requirement["git"], root)
                        != project_git.repository_identity(entry["url"], root)
                        or "scope" in requirement and requirement["scope"] != entry["scope"]
                        or "subDir" in requirement and requirement["subDir"] != entry["subDir"]
                        or requirement.get("rev") not in (None, entry["rev"], entry["inputRev"])):
                    _graph(f"{name} has a stale lock for {requirement['name']}", package=requirement["name"])
    except (KeyError, TypeError, UnicodeError, ValueError) as error:
        if isinstance(error, SimulationError):
            raise
        _graph(f"could not establish the Lake configuration: {error}")
    return Project(view, subdir, name, config_file, manifest_file, tool, config, lock, data)


def _dependency_project(name, entry, parent, context, deadline, frozen):
    base = parent.view.tree.root / parent.subdir
    expected = project_git.local_source(entry["url"], base)
    key = (project_git.repository_identity(entry["url"], base), entry["rev"], entry["subDir"],
           entry["configFile"], entry["manifestFile"])
    if key in frozen:
        project = frozen[key]
    else:
        candidates = [expected] if expected else []
        roots = project_git.source_roots(base, {**_host_env(context.env), "QATLIB_STAGE_DEADLINE": str(deadline)})
        for root in (base, *roots.candidates()):
            candidates.extend(project_git.package_candidates(root, name))
        source = next((path for path in dict.fromkeys(candidates)
                       if project_git.matches_repository(path, base, entry, env=_host_env(context.env), deadline=deadline)), None)
        if source is None:
            _graph(f"no verified local Git source for {name}@{entry['rev']}", package=name)
        tree = _git_tree(source, entry["rev"], entry["rev"], context, deadline)
        project = _project(View(tree), entry["subDir"] or ".", context, deadline,
                           inherited_toolchain=parent.toolchain, config_file=entry["configFile"],
                           manifest_file=entry["manifestFile"])
        frozen[key] = project
    if project.name != name or project.toolchain != parent.toolchain:
        _graph(f"package identity or toolchain mismatch for {name}", package=name)
    return project


def _assert_closure(root, locks, packages):
    """Follow direct edges from the pinned manifests; Lake verifies reachability again."""
    remaining = [(root.name, root.lock)]
    reachable = set()
    while remaining:
        parent, lock = remaining.pop()
        for name in sorted(_direct(lock)):
            if name not in locks or not _same_pin(lock[name], locks[name], root.view.tree.root):
                _graph(f"{parent} requires a different or missing pin for {name}", package=name)
            if name not in reachable:
                reachable.add(name)
                remaining.append((name, packages[name].lock))
    if reachable != locks.keys():
        _graph(f"unreachable packages in the lock for {root.name}: {', '.join(sorted(locks.keys() - reachable))}")


def _effective_locks(upstream, downstream, original, package, spec, context, deadline):
    root = downstream.view.tree.root / downstream.subdir
    if package not in _direct(original.lock) or package not in _direct(downstream.lock):
        _graph(f"{package} must be one direct locked dependency", package=package)
    if upstream.name != package or upstream.toolchain != downstream.toolchain:
        _graph("candidate package name and Lean release must match the consumer")
    if package in upstream.lock:
        _graph("candidate package cannot depend on itself", package=package)
    expected = original.lock
    target_digest = None
    if spec is not None:
        data = _input_bytes(context.base_dir, spec, optional=("allowed_package_changes",), label="expected lock")
        target_digest = _sha(data)
        expected = _lock(data, root)
        allowed = set(_unique([_match(n, NAME, "changed package") for n in _array(
            spec.get("allowed_package_changes", []), "allowed package changes")], "changed package"))
        changes = {name for name in expected.keys() | original.lock.keys() if expected.get(name) != original.lock.get(name)}
        if changes - {package} != allowed - {package} or (package in allowed and package not in changes):
            _graph("expected lock changes differ from allowed_package_changes")
        if package not in _direct(expected):
            _graph("expected lock must retain the selected direct dependency", package=package)
        old, new = _pin(original.lock[package], root), _pin(expected[package], root)
        if old["origin"] != new["origin"] or old["scope"] != new["scope"]:
            _graph("expected lock changes the selected package's repository or scope", package=package)
    if downstream.lock_bytes != original.lock_bytes and _sha(downstream.lock_bytes or b"") != target_digest:
        _graph("consumer patch changes its lock without the exact expected_lock")
    if _direct(expected) != _direct(downstream.lock):
        _graph("effective lock and consumer disagree on direct dependencies")
    for name, entry in upstream.lock.items():
        if not _same_pin(entry, expected.get(name), root):
            _graph(f"candidate requires a different locked dependency: {name}; supply a reviewed expected_lock",
                   package=name)

    frozen = {}
    up_packages = {name: _dependency_project(name, entry, upstream, context, deadline, frozen)
                   for name, entry in upstream.lock.items()}
    _assert_closure(upstream, upstream.lock, up_packages)
    # All effective non-candidate pins are frozen before materializing either
    # side. The root graph can contain other direct dependencies of its own.
    down_pins = {name: entry for name, entry in expected.items() if name != package}
    reachable = set(up_packages)
    other_reachable = set()
    queue = sorted(_direct(downstream.lock) - {package})
    down_packages = dict(up_packages)
    while queue:
        name = queue.pop()
        if name in other_reachable:
            continue
        if name not in down_pins:
            _graph(f"missing effective dependency: {name}", package=name)
        if name not in reachable:
            down_packages[name] = _dependency_project(name, down_pins[name], downstream, context, deadline, frozen)
        reachable.add(name)
        other_reachable.add(name)
        for child in _direct(down_packages[name].lock):
            if child == package:
                _graph(f"another direct package also requires {package}; candidate pin cannot be isolated", package=package)
            if not _same_pin(down_packages[name].lock[child], down_pins.get(child), root):
                _graph(f"{name} requires a different locked dependency: {child}", package=child)
            queue.append(child)
    if reachable != down_pins.keys():
        _graph("effective lock has unreachable pins; supply a reviewed expected_lock to remove them",
               packages=sorted(down_pins.keys() - reachable))
    for name in expected.keys() | original.lock.keys():
        if name != package and expected.get(name) != original.lock.get(name) and name in other_reachable and name not in up_packages:
            _graph(f"expected lock changes an unrelated dependency: {name}", package=name)
    for name in _direct(downstream.lock) - {package}:
        if not _same_pin(downstream.lock[name], expected[name], root):
            _graph(f"consumer direct declaration does not select the effective pin for {name}", package=name)
    changes = [{"package": name, "before": _pin(original.lock.get(name), root), "after": _pin(expected.get(name), root)}
               for name in sorted(original.lock.keys() | expected.keys()) if original.lock.get(name) != expected.get(name)]
    effective = {name: _pin(entry, root) for name, entry in down_pins.items()}
    effective[package] = {"type": "path", "copy": False, "scope": original.lock[package]["scope"],
                          "candidate_digest": upstream.view.digest(), "configFile": upstream.config_file,
                          "manifestFile": upstream.manifest_file if upstream.lock_bytes is not None else None}
    evidence = {"package": package, "original_pin": _pin(original.lock[package], root),
                "original_lock_sha256": _sha(original.lock_bytes), "expected_lock_sha256": target_digest,
                "candidate_lock_sha256": _sha(upstream.lock_bytes) if upstream.lock_bytes is not None else None,
                "effective_lock_sha256": _sha(_json(effective)), "pin_changes": changes,
                "resolved_provider": None, "native_override": {"argv": ["--packages", ".lake/package-overrides.json"],
                                                                "candidate": effective[package]}, "verified": False}
    return evidence, up_packages, down_packages, down_pins


def _modules(project, paths=None):
    if paths is None:
        paths = project.paths()
    config = project.config or {}
    bases = {config.get("srcDir", ".")}
    bases.update(lib.get("srcDir", config.get("srcDir", ".")) for lib in config.get("lean_lib", []))
    result = {}
    for path in sorted(paths):
        if not path.endswith(".lean"):
            continue
        for base in sorted(bases, key=lambda name: (-len(name), name)):
            if _within(path, base) and path != base:
                relative = path if base == "." else path[len(base) + 1:]
                result.setdefault(relative[:-5].replace("/", "."), path)
    return result


def _name(value):
    value = _string(value, "Lean name")
    try:
        declarations.name_parts(value)
    except ValueError as error:
        _invalid(str(error))
    return value


def _check_image(view, path, digest, context, deadline):
    entry = view.get(path, context, deadline)
    actual = _sha(entry[1]) if entry is not None else None
    if actual != digest:
        raise SimulationError("source_mismatch", f"overlay image differs: {path}")
    return entry


def _overlay(base, subdir, spec, context, deadline):
    _object(spec, ("closure_source", "files"), ("patch", "extra_paths"), label="overlay")
    closure = View(_source(spec["closure_source"], context, deadline))
    images = ("expected_before_sha256", "expected_after_sha256")
    files = []
    destinations = []
    edits = {}
    patch = spec.get("patch")
    if "patch" in spec and not isinstance(patch, dict):
        _invalid("overlay patch must be an object")
    for row in _array(spec["files"], "closure files", required=True):
        _object(row, ("source_module", "source_path", "source_sha256", "destination_module", "destination_path", *images),
                label="overlay closure file")
        source_path, dest_path = _path(row["source_path"]), _path(row["destination_path"])
        src_module, dst_module = _name(row["source_module"]), _name(row["destination_module"])
        if not _within(dest_path, subdir):
            _invalid(f"destination escapes candidate package: {dest_path}")
        for path, module in ((source_path, src_module), (dest_path, dst_module)):
            expected = "/".join(declarations.name_parts(module)) + ".lean"
            if path != expected and not path.endswith("/" + expected):
                _invalid(f"module and source path disagree: {module}, {path}")
        source_digest = _match(row["source_sha256"], SHA, "source SHA-256")
        before, after = row[images[0]], _match(row[images[1]], SHA, "destination SHA-256")
        if before is not None:
            _match(before, SHA, "preimage SHA-256")
        payload = _check_image(closure, source_path, source_digest, context, deadline)
        _check_image(base, dest_path, before, context, deadline)
        if source_digest == after:
            edits[dest_path] = payload
        destinations.append(dest_path)
        files.append(dict(row))
    _inventory_paths(row["source_path"] for row in files)
    for key in ("source_module", "destination_module"):
        _unique([row[key] for row in files], key)
    extras = []
    for row in _array(spec.get("extra_paths", []), "overlay extra paths"):
        _object(row, ("path", "role", *images), label="overlay extra path")
        path = _path(row["path"])
        if not _within(path, subdir):
            _invalid(f"overlay extra path escapes candidate package: {path}")
        _string(row["role"], "overlay file role")
        for key in images:
            if row[key] is not None:
                _match(row[key], SHA, "overlay extra path SHA-256")
        if row[images[0]] == row[images[1]]:
            _invalid(f"overlay extra path must change: {path}")
        _check_image(base, path, row[images[0]], context, deadline)
        destinations.append(path)
        extras.append(dict(row))
    _inventory_paths(destinations)
    if patch is not None:
        patch_data = _input_bytes(context.base_dir, patch, label="overlay patch")
        patched = _patch(base, patch_data, context, deadline)
        if patched.keys() - set(destinations):
            _invalid("overlay patch changes paths outside the reviewed closure and extra_paths")
        edits.update(patched)
    candidate = View(base.tree, edits)
    _inventory_paths(candidate.paths())
    for row, path in zip([*files, *extras], destinations):
        _check_image(candidate, path, row[images[1]], context, deadline)
    return candidate, closure, {"closure_source": closure.tree.identity(), "files": files, "extra_paths": extras,
                                "patch_sha256": patch["sha256"] if patch is not None else None}


def _verify_closure(closure, overlay, baseline, candidate, packages, context, deadline):
    source_project = _project(closure, ".", context, deadline)
    if source_project.toolchain != candidate.toolchain:
        _graph("closure source uses a different Lean release")
    source_modules = _modules(source_project)
    destination_modules = _modules(candidate)
    source_rows = {row["source_module"]: row for row in overlay["files"]}
    dest_rows = {row["destination_module"]: row for row in overlay["files"]}
    baseline_modules = _modules(baseline)
    external_modules = {}
    for name, dep in packages.items():
        for module in _modules(dep):
            external_modules.setdefault(module, []).append(name)
    builtin = {"Init", "Lean", "Std", "Lake", "LeanChecker"}
    # A closure source may depend on the receiving library by its old pin.
    # Only the actual receiving tree and frozen candidate dependencies count as
    # providers for imports that are not part of the reviewed closure.
    available = (baseline_modules.keys() & destination_modules.keys()) - dest_rows.keys()
    source_seen = set()
    for row in overlay["files"]:
        src, dst = row["source_module"], row["destination_module"]
        if (source_modules.get(src) != row["source_path"]
                or _at(candidate.subdir, destination_modules.get(dst, "<missing>")) != row["destination_path"]):
            raise SimulationError("source_mismatch", f"closure module does not match the Lake source layout: {src} → {dst}")
        for tree, file, module, earlier, reviewed, from_closure in (
                (closure, row["source_path"], src, source_seen | available, source_rows, True),
                (candidate.view, row["destination_path"], dst, available, dest_rows, False)):
            raw = tree.content(file, context, deadline).decode("utf-8")
            imports, _ = lean_source.import_header(raw)
            for imported in imports:
                if imported in earlier:
                    continue
                if imported not in reviewed:
                    if imported.split(".", 1)[0] in builtin:
                        continue
                    providers = external_modules.get(imported, [])
                    if len(providers) == 1:
                        name = providers[0]
                        if not from_closure or _same_pin(source_project.lock.get(name), candidate.lock[name], closure.tree.root):
                            continue
                raise SimulationError("closure_incomplete", f"{module} imports {imported} without an earlier verified provider")
        source_seen.add(src)
        available.add(dst)


def _retirement(downstream, subdir, spec, context, deadline):
    retired = {}
    paths = []
    for row in _array(spec.get("retire", []), "retire"):
        _object(row, ("path", "sha256"), label="retired file")
        path = _path(row["path"])
        paths.append(path)
        digest = _match(row["sha256"], SHA, "retired SHA-256")
        entry = downstream.get(_at(subdir, path), context, deadline)
        if entry is None or _sha(entry[1]) != digest:
            raise SimulationError("retirement_drift", f"retire file is missing or changed: {path}", path=path)
        retired[path] = digest
    _inventory_paths(paths)
    modules = _unique([_name(name) for name in _array(spec.get("retired_modules", []), "retired modules")], "retired module")
    names = _unique([_name(name) for name in _array(spec.get("retired_names", []), "retired names")], "retired name")
    roots = _unique([_path(path, root=True) for path in _array(spec.get("residual_roots", []), "residual roots")], "residual root")
    return {"files": retired, "retired_modules": modules, "retired_names": names, "residual_roots": roots}


def _gate_evidence(row, project, context, deadline):
    if row["driver"] == "lean":
        path = row["path"]
    else:
        path = row.get("path")
        if project.config is not None:
            driver = project.config.get(row["driver"] + "Driver", "test" if row["driver"] == "test" else "")
            for exe in project.config.get("lean_exe", []):
                if exe.get("name") == driver:
                    main = exe.get("root", exe["name"])
                    entry = _at(_at(project.config.get("srcDir", "."), exe.get("srcDir", ".")),
                                main.replace(".", "/") + ".lean")
                    if path and path != entry:
                        _invalid("gate path does not match its Lake driver")
                    path = entry
                    break
        if "sha256" in row and not path:
            _invalid("gate requires the source path for its driver digest")
    if path:
        data = project.content(path, context, deadline)
        digest = _sha(data)
        if row.get("sha256", digest) != digest:
            raise SimulationError("source_mismatch", f"gate driver SHA-256 differs: {path}")
        return {**row, "path": path, "sha256": digest}
    return row


@dataclass(frozen=True)
class SimulationPlan:
    data: dict
    upstream: Project
    downstream: Project
    upstream_packages: dict[str, Project]
    downstream_packages: dict[str, Project]
    downstream_pins: dict
    downstream_patch: dict
    closure_source: Tree | None
    deadline: float
    preflight_ms: int
    home: Path

    @property
    def plan_digest(self):
        return self.data["plan_digest"]

    @property
    def planned_writes(self):
        return self.data["planned_writes"]

    def source_trees(self):
        trees = [self.upstream.view.tree, self.downstream.view.tree,
                 *(dep.view.tree for dep in self.downstream_packages.values())]
        if self.closure_source is not None:
            trees.append(self.closure_source)
        return trees


def _state_home(context, inputs):
    home = Path(os.path.abspath(Path(context.env["QATLIB_HOME"]).expanduser())) if context.env.get("QATLIB_HOME") else qatlib_home(context.env)
    root = home / "state/simulations"
    if any(path.resolve() != path or project_git.redirected_directory(path) for path in (home, root.parent, root)):
        raise SimulationError("isolation_unavailable", "simulation state has a redirected ancestor")
    pool = pool_paths({**_host_env(context.env), "QATLIB_HOME": str(home)})[2].resolve()
    if any(project_git.redirected_directory(pool / name) for name in ("ledger.lock", "ledger.json")):
        raise SimulationError("isolation_unavailable", "the local admission ledger is redirected")
    if any(root.is_relative_to(tree.root) or pool.is_relative_to(tree.root) for tree in inputs):
        raise SimulationError("isolation_unavailable", "simulation state overlaps an input source")
    return home


def _plan(spec, context, started):
    _object(spec, ("schema", "upstream", "downstream", "verification"), label="simulation plan")
    if type(spec["schema"]) is not int or spec["schema"] != 1:
        _invalid("unsupported simulation plan schema")
    up = _object(spec["upstream"], ("mode", "source"), ("package_subdir", "overlay"), label="upstream")
    down = _object(spec["downstream"], ("repo", "package"), ("ref", "expect_commit", "project_subdir", "patch", "retire",
                   "retired_modules", "retired_names", "residual_roots", "expected_lock"), label="downstream")
    mode = up["mode"]
    if mode not in ("candidate", "overlay") or (mode == "overlay") != ("overlay" in up):
        _invalid("upstream mode and overlay fields disagree")
    if "expected_lock" in down and not isinstance(down["expected_lock"], dict):
        _invalid("expected_lock must be an object")
    verification = _verification(spec["verification"])
    deadline = started + verification["timeout_seconds"]
    package = _match(down["package"], NAME, "selected dependency package")
    up_subdir, down_subdir = (_path(side.get(key, "."), root=True) for side, key in
                              ((up, "package_subdir"), (down, "project_subdir")))
    base = View(_source(up["source"], context, deadline))
    closure = overlay = None
    candidate = base
    if mode == "overlay":
        candidate, closure, overlay = _overlay(base, up_subdir, up["overlay"], context, deadline)
    frozen_down = View(_source({"kind": "git", **{key: down[key] for key in ("repo", "ref", "expect_commit") if key in down}},
                               context, deadline, snapshot=False))
    patched = {}
    if "patch" in down:
        patch = _input_bytes(context.base_dir, down["patch"], optional=("paths",), label="consumer patch")
        patched = _patch(frozen_down, patch, context, deadline)
        if "paths" in down["patch"]:
            paths = [_path(path) for path in _array(down["patch"]["paths"], "consumer patch paths", required=True)]
            _inventory_paths(paths)
            if patched.keys() != set(paths):
                _invalid("consumer patch paths differ from the reviewed set")
    down_view = View(frozen_down.tree, patched)
    retire = _retirement(down_view, down_subdir, down, context, deadline)
    retired = View(frozen_down.tree, {**patched, **{_at(down_subdir, path): None for path in retire["files"]}})
    upstream = _project(candidate, up_subdir, context, deadline)
    downstream = _project(retired, down_subdir, context, deadline)
    original = _project(frozen_down, down_subdir, context, deadline)
    dependency, up_deps, down_deps, pins = _effective_locks(upstream, downstream, original, package,
                                                           down.get("expected_lock"), context, deadline)
    if closure is not None:
        _verify_closure(closure, overlay, _project(base, up_subdir, context, deadline), upstream, up_deps, context, deadline)
    for path in verification["probes"]:
        _probe_imports(downstream.content(path, context, deadline).decode("utf-8"), path)
    projects = {"upstream": upstream, "downstream": downstream}
    for gates in ("axiom_audit", "extra_gates"):
        verification[gates] = [_gate_evidence(row, projects[row["package_side"]], context, deadline)
                               for row in verification[gates]]
    inputs = [base.tree, frozen_down.tree, *(dep.view.tree for dep in down_deps.values())]
    if closure is not None:
        inputs.append(closure.tree)
    home = _state_home(context, inputs)
    state = home / "state/simulations/<run-id>"
    planned_writes = [
        {"actor": "qatlib", "path": str(state / "receipt.json"), "purpose": "simulation evidence"},
        {"actor": "qatlib", "path": str(state / "logs"), "purpose": "bounded stage diagnostics"},
        {"actor": "Git/Lake", "path": str(state / "work/upstream"), "purpose": "candidate tree, dependencies and local build"},
        {"actor": "Git/Lake", "path": str(state / "work/downstream"), "purpose": "consumer tree, dependencies and local build"},
        {"actor": "qatlib", "path": str(state / "work/downstream" / down_subdir / ".lake/package-overrides.json"),
         "purpose": "native candidate path override and reviewed Git pins"},
        {"actor": "qatlib", "path": str(state / "work/retired"), "purpose": "quarantine files from the retire list"},
        {"actor": "qatlib", "path": str(state / "work"), "purpose": "private temporary, home and displaced-file storage"},
        {"actor": "qatlib", "path": str(pool_paths({**_host_env(context.env), "QATLIB_HOME": str(home)})[2]),
         "purpose": "local admission lease"},
        {"actor": "qatlib", "path": str(state / "recycle") if sys.platform.startswith("linux") else "operating system recycle bin",
         "purpose": "recycle successful temporary work"},
    ]
    evidence = {"mode": mode, "upstream": upstream.identity(), "downstream": downstream.identity(),
                "dependency": dependency, "scope": verification, "retirement": retire,
                "frozen_dependencies": {side: {name: dep.identity() for name, dep in deps.items()}
                                        for side, deps in (("upstream", up_deps), ("downstream", down_deps))},
                "overlay": overlay, "downstream_patch_sha256": down.get("patch", {}).get("sha256"),
                "downstream_patch_paths": sorted(patched)}
    _remaining(deadline)
    return SimulationPlan({**evidence, "plan_digest": _sha(_json(evidence)), "planned_writes": planned_writes},
                          upstream, downstream, up_deps, down_deps, pins, patched,
                          closure.tree if closure else None, deadline, int((time.monotonic() - started) * 1000), home)


def plan_simulation(spec, context=None):
    """Freeze a parsed schema-1 plan or a plan filename without changing host state."""
    started = time.monotonic()
    context = context or SimulationContext()
    if isinstance(spec, (str, Path)):
        path = Path(os.path.abspath(context.base_dir / spec))
        try:
            spec = _decode(_regular(path))
        except (UnicodeError, OSError, ValueError) as error:
            _invalid(f"cannot read simulation plan: {error}")
        context = replace(context, base_dir=path.parent)
    try:
        return _plan(spec, context, started)
    except (UnicodeError, TypeError) as error:
        _invalid(f"invalid simulation input: {error}")
    except SIMULATION_FAILURES as error:
        if isinstance(spec, dict):
            upstream, verification = spec.get("upstream"), spec.get("verification")
            error.simulation_mode = upstream.get("mode") if isinstance(upstream, dict) else None
            error.simulation_extra = bool(isinstance(verification, dict) and verification.get("extra_gates"))
        error.simulation_preflight_ms = int((time.monotonic() - started) * 1000)
        raise


def _probe_imports(raw, path):
    masked = lean_source.mask_comments(raw, preserve_escaped_identifiers=True).lstrip("\ufeff")
    imports, _ = lean_source.import_header(raw)
    if (not re.match(r"\s*module\b", masked) or not imports
            or re.search(r"\bimport\s+all\b|\b(?:noncomputable|unsafe|axiom|sorry|admit)\b", masked)):
        raise SimulationError("invalid_probe", f"expected an ordinary module consumer with explicit public imports: {path}")
    return imports


def _private_write(path, data, *, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)


def _nonbuild_symlink(project, path, required_paths):
    """Only allow omission outside the reviewed paths and declared TOML source layout."""
    path, subdir = path.casefold(), project.subdir.casefold()
    if _within(subdir, path):
        return False
    if not _within(path, subdir):
        return True
    if project.config is None or path.endswith((".lean", ".c", ".cc", ".cpp", ".cxx", ".h", ".hpp")):
        return False
    config = project.config
    source = config.get("srcDir", ".")
    required = {source, *required_paths}
    for section in ("lean_lib", "lean_exe"):
        for item in config.get(section, []):
            base = item.get("srcDir", source)
            required.add(base)
            names = [item.get("root", item.get("name"))] if section == "lean_exe" else item.get("roots", [item.get("name")])
            globs = item.get("globs", [])
            if not isinstance(names, list) or not isinstance(globs, list):
                return False
            for name in (*names, *globs):
                if not isinstance(name, str):
                    return False
                name = name.removesuffix(".+").removesuffix(".*")
                if not name or "*" in name or "+" in name:
                    return False
                required.add(_at(base, name.replace(".", "/")))
    required = {_at(subdir, rel.casefold()) for rel in required - {"."}}
    return not any(_within(path, ref) or _within(ref, path) for ref in required)


def _snapshot(tree, dest, context, deadline, *, skip_symlink):
    if tree.root.resolve() != tree.root or project_git.redirected_directory(tree.root):
        raise SimulationError("source_mismatch", "frozen source root is now redirected")
    dest.mkdir(parents=True, mode=0o700)
    if not tree.commit:
        _verify_snapshot(tree, context, deadline)
        for path, (mode, _) in tree.entries.items():
            _remaining(deadline)
            _private_write(dest / path, tree.read(path, context, deadline), mode=int(mode, 8) & 0o777)
        _verify_snapshot(tree, context, deadline)
        return

    def git(*args, data=None):
        return _git(dest, context.env, deadline, *args, data=data, transfer=True)

    # File transport copies the frozen objects without sharing connections to
    # the source's index or object store. Export raw blobs to avoid attributes,
    # filters and export-ignore changing the reviewed input bytes.
    git("init", "--quiet")
    git("fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "--depth=1", tree.root.as_uri(), tree.commit)
    if git("rev-parse", tree.commit + "^{tree}").decode().strip() != tree.tree:
        raise SimulationError("source_mismatch", "private Git transfer does not match the frozen tree")
    git("update-ref", "--no-deref", "HEAD", tree.commit)
    git("read-tree", tree.commit)
    entries = [(path, entry) for path, entry in tree.entries.items() if path not in tree.symlinks]
    for offset in range(0, len(entries), 32):
        batch = entries[offset:offset + 32]
        data = git("cat-file", "--batch", data="".join(oid + "\n" for _, (_, oid) in batch).encode())
        index = 0
        for path, (mode, oid) in batch:
            end = data.index(b"\n", index)
            actual, kind, size = data[index:end].split()
            if actual.decode() != oid or kind != b"blob":
                raise SimulationError("source_mismatch", f"private Git export mismatch: {path}")
            index = end + 1 + int(size)
            _private_write(dest / path, data[end + 1:index], mode=int(mode, 8) & 0o777)
            index += 1
    for path, link in tree.symlinks.items():
        _remaining(deadline)
        private_path = dest / path
        private_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            private_path.symlink_to(link.filesystem_target(), target_is_directory=link.directory)
        except OSError as error:
            if getattr(error, "winerror", None) != 1314 or not skip_symlink(path):
                raise SimulationError("source_mismatch", f"could not materialize Git symlink {path!r}: {error}",
                                      path=path) from error


def _apply_edits(root, edits, quarantine, deadline):
    for path, entry in edits.items():
        _remaining(deadline)
        dest = root / path
        if dest.exists():
            displaced = quarantine / path
            displaced.parent.mkdir(parents=True, exist_ok=True)
            dest.rename(displaced)
        if entry is not None:
            mode, data = entry
            _private_write(dest, data, mode=int(mode, 8) & 0o777)


def _module_files(project, root, directory):
    modules = _modules(project)
    physical = {name: root / path for name, path in modules.items() if _within(path, directory)
                or path == directory + ".lean"}
    if not physical:
        raise SimulationError("collision", f"conflict root has no Lean sources: {directory}")
    # A file under a non-default srcDir participates at its most specific
    # module name, rather than also under its project-relative filesystem path.
    result = {}
    visited = set()
    for name, path in sorted(physical.items(), key=lambda item: len(item[0].split("."))):
        if path not in visited:
            result[name] = path
            visited.add(path)
    return result


def _syntax_exception_key(row):
    return row["local"], row["upstream"], row["category"], tuple(row["terminals"])


def _conflict_scan(projects, roots, scope, deadline):
    from qatlib.env.conflicts import explicit_exports, global_syntax, may_share_export
    from qatlib.lean.promotion import check_export

    counts = []
    exceptions = {_syntax_exception_key(row): row for row in scope["conflict_exceptions"]}
    matched = set()
    for pair in scope["conflict_roots"]:
        local = _module_files(projects["downstream"], roots["downstream"], pair["local"])
        upstream = _module_files(projects["upstream"], roots["upstream"], pair["upstream"])
        shared = local.keys() & upstream.keys()
        if shared:
            raise SimulationError("collision", "duplicate Lean modules: " + ", ".join(sorted(shared)))
        names, syntax, endpoints = {}, {}, {}
        for path in local.values():
            _remaining(deadline)
            raw = path.read_text(encoding="utf-8")
            for name in explicit_exports(raw):
                names[name] = path
                endpoints.setdefault(name[0], set()).add(name[-1])
            for rule in global_syntax(raw):
                syntax.setdefault(rule, []).append(path)
        for path in upstream.values():
            _remaining(deadline)
            raw = path.read_text(encoding="utf-8")
            overlap = explicit_exports(raw) & names.keys() if may_share_export(raw, endpoints) else set()
            if overlap:
                name = min(overlap)
                raise SimulationError("collision", f"duplicate export {'.'.join(name)}: {names[name]} and {path}")
            for rule in sorted(global_syntax(raw) & syntax.keys()):
                for local_path in syntax[rule]:
                    key = (local_path.relative_to(roots["downstream"]).as_posix(),
                           path.relative_to(roots["upstream"]).as_posix(), *rule)
                    if key not in exceptions:
                        raise SimulationError("collision", f"global syntax {rule}: {local_path} and {path}")
                    matched.add(key)
        exports = check_export(roots["upstream"], list(upstream.values()))
        if exports["errors"]:
            raise SimulationError("source_mismatch", exports["errors"][0])
        counts.append({"roots": pair, "downstream_files": len(local), "upstream_files": len(upstream)})
    if exceptions.keys() - matched:
        raise SimulationError("collision", "a reviewed syntax exception did not match the frozen sources")
    return {"coverage": counts, "syntax_exceptions": scope["conflict_exceptions"]}


def _check_retired(project, root, retirement, deadline):
    modules = set(retirement["retired_modules"])
    names = set(retirement["retired_names"])
    tokens = modules | names
    paths = project.paths()
    covered = sorted(p for p in paths if p.endswith(".lean") or
                     any(_within(p, rel) for rel in retirement["residual_roots"]))
    missing_roots = [rel for rel in retirement["residual_roots"]
                     if not any(_within(p, rel) for p in covered) and not any(_within(p, rel) for p in retirement["files"])]
    if missing_roots:
        raise SimulationError("retirement_drift", f"residual root has no files: {missing_roots[0]}")
    paths_by_module = _modules(project)
    for mod, path in sorted(paths_by_module.items()):
        if mod in modules:
            raise SimulationError("retirement_residue", f"retired module still exists: {mod} ({path})", path=path)
    if not tokens:
        return covered
    ref = re.compile(r"(?<![\w'«»])(?:" + "|".join(map(re.escape, sorted(tokens, key=len, reverse=True))) + r")(?![\w'«»])")
    for path in covered:
        _remaining(deadline)
        text = (root / path).read_text(encoding="utf-8")
        if path.endswith(".lean"):
            if names:
                exported = declarations.declaration_kinds(text, include_private=True)
                if found := names & {".".join(parts) for parts in exported}:
                    raise SimulationError("retirement_residue", f"retired declaration {min(found)} in {path}", path=path)
            text = lean_source.mask_comments(text, preserve_escaped_identifiers=True)
        if found := ref.search(text):
            raise SimulationError("retirement_residue", f"retired reference {found[0]} in {path}", path=path)
    return covered


def _stages(mode, extra):
    return [{"id": name, "status": "not_run"} for name in STAGES
            if (name != "overlay" or mode == "overlay") and (name != "extra_gates" or extra)]


def _failure_info(error):
    if isinstance(error, SimulationError):
        return error.code, error.category, str(error), error.fields
    if isinstance(error, KeyboardInterrupt):
        return 130, "cancelled", "interrupted by user", {}
    from qatlib._commands.result import failure
    code, category = failure(error)
    text = str(error)
    if isinstance(error, subprocess.CalledProcessError):
        text = f"{Path(error.cmd[0]).name} exited with status {error.returncode}"
        category = getattr(error, "category", category)
    if isinstance(error, subprocess.TimeoutExpired):
        text = "simulation deadline or process timeout reached"
    return code, category, text, {}


SIMULATION_FAILURES = (KeyboardInterrupt, OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError)


def _receipt(data, status, code=0, error=None):
    findings = []
    if error is not None:
        _, category, detail, fields = _failure_info(error)
        findings.append({"severity": "error", "category": category, "detail": detail, **fields})
    return {"schema": SCHEMA, "command": "check", "status": status, "exit_code": code,
            "retryable": code == 75, "data": data, "diagnostics": findings}


def planned_receipt(plan):
    data = {**plan.data, "run_id": None, "evidence_scope": "simulation", "cache": {"status": "not_accessed",
            "may_read_public": plan.data["scope"]["cache_policy"] == "public_read"}, "writes": [],
            "isolation": {"level": "planned_private_workspaces", "process_sandbox": False},
            "cleanup": {"status": "not_run"},
            "stages": _stages(plan.data["mode"], plan.data["scope"]["extra_gates"])}
    data["stages"][0].update(status="passed", elapsed_ms=plan.preflight_ms)
    return _receipt(data, "planned")


def failed_preflight(error):
    code, category, _, _ = _failure_info(error)
    mode = getattr(error, "simulation_mode", None)
    stages = _stages(mode, getattr(error, "simulation_extra", False))
    stages[0].update(status="cancelled" if code in (130, 143) else "failed", category=category,
                     elapsed_ms=getattr(error, "simulation_preflight_ms", 0))
    return _receipt({"mode": mode, "run_id": None, "plan_digest": None, "evidence_scope": "simulation", "stages": stages,
                     "planned_writes": [], "writes": [], "cleanup": {"status": "not_run"}},
                    "cancelled" if code in (130, 143) else "failed", code, error)


class _Run:
    def __init__(self, plan, context):
        self.plan = plan
        self.context = context
        self.data = planned_receipt(plan)["data"]
        self.data["dependency"] = dict(self.data["dependency"])
        self.data["skipped_nonbuild_symlinks"] = []
        self.run_id = uuid.uuid4().hex
        self.root = plan.home / "state/simulations" / self.run_id
        self.work = self.root / "work"
        self.repos = {side: self.work / side for side in ("upstream", "downstream")}
        self.projects = {side: getattr(plan, side) for side in self.repos}
        self.roots = {side: path / self.projects[side].subdir for side, path in self.repos.items()}
        self.dependencies = {side: getattr(plan, side + "_packages") for side in self.repos}
        self.scope = self.data["scope"]
        self.stage = None
        self.log_count = 0
        self.override = None
        self.protected = {}
        self.env = _host_env(context.env)
        self.env["QATLIB_HOME"] = str(plan.home)
        self.env["QATLIB_STAGE_DEADLINE"] = str(plan.deadline)

    def writes(self, actor, path, purpose):
        self.data["writes"].append({"actor": actor, "path": str(path), "purpose": purpose})

    def step(self, name, action):
        self.stage = row = next(stage for stage in self.data["stages"] if stage["id"] == name)
        started = time.monotonic()
        try:
            _remaining(self.plan.deadline)
            result = action()
            row["status"] = "passed"
            if result is not None:
                row["evidence"] = result
        except SIMULATION_FAILURES as error:
            code, category, _, _ = _failure_info(error)
            row.update(status="cancelled" if code in (130, 143) else "failed", category=category)
            if isinstance(error, subprocess.CalledProcessError):
                row["child_exit_code"] = error.returncode
            raise
        finally:
            row["elapsed_ms"] = int((time.monotonic() - started) * 1000)

    def snapshot(self):
        for side, repo in self.repos.items():
            required = [pair["local" if side == "downstream" else "upstream"] for pair in self.scope["conflict_roots"]]
            required.extend(gate["path"] for gates in ("axiom_audit", "extra_gates") for gate in self.scope[gates]
                            if gate["package_side"] == side and "path" in gate)
            if side == "downstream":
                required.extend(self.scope["probes"])
                required.extend(self.data["retirement"]["residual_roots"])
            self.snapshot_project(self.projects[side], repo, required)

    def snapshot_project(self, project, dest, required=()):
        def skip_symlink(path):
            if not _nonbuild_symlink(project, path, required):
                return False
            self.data["skipped_nonbuild_symlinks"].append((dest / path).relative_to(self.work).as_posix())
            return True

        _snapshot(project.view.tree, dest, self.context, self.plan.deadline, skip_symlink=skip_symlink)

    def overlay(self):
        if self.plan.closure_source.commit is None:
            _verify_snapshot(self.plan.closure_source, self.context, self.plan.deadline)
        _apply_edits(self.repos["upstream"], self.plan.upstream.view.edits,
                     self.work / "displaced/upstream", self.plan.deadline)
        from qatlib.lean.promotion import check_export
        repo = self.repos["upstream"]
        paths = [path for path, entry in self.plan.upstream.view.edits.items() if entry and path.endswith(".lean")]
        report = check_export(repo, paths)
        if report["errors"]:
            raise SimulationError("source_mismatch", report["errors"][0])
        return {"verified_files": len(paths), "source_digest": self.plan.upstream.view.digest()}

    def retire(self):
        _apply_edits(self.repos["downstream"], self.plan.downstream_patch,
                     self.work / "displaced/downstream", self.plan.deadline)
        retirement = self.data["retirement"]
        root = self.roots["downstream"]
        quarantine = self.work / "retired"
        for path, expected in retirement["files"].items():
            _remaining(self.plan.deadline)
            original = root / path
            if _sha(_regular(original)) != expected:
                raise SimulationError("retirement_drift", f"private retire file changed: {path}")
            target = quarantine / path
            target.parent.mkdir(parents=True, exist_ok=True)
            original.rename(target)
            if original.exists() or _sha(_regular(target)) != expected:
                raise SimulationError("retirement_drift", f"retirement could not be verified: {path}")
        covered = _check_retired(self.plan.downstream, root, retirement, self.plan.deadline)
        base = replace(self.plan.downstream, view=View(self.plan.downstream.view.tree))
        return {"removed": list(retirement["files"]),
                "base_already_missing_modules": sorted(set(retirement["retired_modules"]) - _modules(base).keys()),
                "scanned_files": covered}

    def materialize_dependencies(self):
        for side, root in self.roots.items():
            project = self.projects[side]
            self.protect(root, project)
            for name, dep in sorted(self.dependencies[side].items()):
                target = root / ".lake/packages" / name
                self.snapshot_project(dep, target)
                self.protect(target / dep.subdir, dep)
        self.override = self.roots["downstream"] / ".lake/package-overrides.json"
        candidate = self.plan.upstream
        dep = self.data["dependency"]
        entries = [{"name": dep["package"], "scope": dep["original_pin"]["scope"], "inherited": False,
                    "type": "path", "copy": False, "configFile": candidate.config_file,
                    "manifestFile": candidate.manifest_file if candidate.lock_bytes is not None else None,
                    "dir": Path(os.path.relpath(self.roots["upstream"], self.roots["downstream"])).as_posix()}]
        entries += [entry for _, entry in sorted(self.plan.downstream_pins.items())]
        override = _json({"schemaVersion": "1.3.0", "packages": entries})
        _private_write(self.override, override)
        self.protected[self.override] = override
        dep["native_override"] = {"path": self.override.relative_to(self.root).as_posix(), "sha256": _sha(override),
                                  "candidate": entries[0], "argv": ["--packages", ".lake/package-overrides.json"]}
        return {"materialized": {side: sorted(deps) for side, deps in self.dependencies.items()},
                "native_graph_checked_in": ["upstream_build", "downstream_build", "interface", "axioms"]}

    def protect(self, root, project):
        if project.manifest_file:
            self.protected[root / project.manifest_file] = project.lock_bytes

    def verify_locks(self):
        for path, original in self.protected.items():
            _remaining(self.plan.deadline)
            try:
                actual = _regular(path)
            except FileNotFoundError:
                actual = None
            if actual != original:
                raise SimulationError("lock_mutated", f"private manifest or override changed: {path.relative_to(self.root)}")

    def prepare_runtime(self):
        _remaining(self.plan.deadline)
        self.installed = toolchain.resolve_installed_toolchain(self.roots["upstream"], self.env)
        control = self.work / "control"
        control.mkdir(mode=0o700)
        config = resources.resolve_config(control, env=self.env)
        self.runtime = config.environment(self.env)
        self.runtime["QATLIB_STAGE_DEADLINE"] = str(self.plan.deadline)
        private_home = self.work / "home"
        temp_dir = self.work / "tmp"
        private_home.mkdir(mode=0o700)
        temp_dir.mkdir(mode=0o700)
        child = {key: value for key, value in self.runtime.items() if key.upper() in
                 {"PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "LEAN_NUM_THREADS"}}
        child = self.installed.environment(child)
        child = project_git.read_environment(child)
        child.update(HOME=str(private_home), USERPROFILE=str(private_home), TMP=str(temp_dir), TEMP=str(temp_dir),
                     TMPDIR=str(temp_dir), XDG_CACHE_HOME=str(private_home / "cache"),
                     XDG_CONFIG_HOME=str(private_home / "config"), XDG_DATA_HOME=str(private_home / "data"),
                     LAKE_CACHE_DIR=str(self.work / "cache"), ELAN_HOME=str(private_home / "elan"),
                     GIT_CEILING_DIRECTORIES=str(self.work),
                     GIT_CONFIG_COUNT="3", GIT_CONFIG_KEY_0="core.fsmonitor", GIT_CONFIG_VALUE_0="false",
                     GIT_CONFIG_KEY_1="core.autocrlf", GIT_CONFIG_VALUE_1="false",
                     GIT_CONFIG_KEY_2="init.templateDir", GIT_CONFIG_VALUE_2="",
                     LAKE_ARTIFACT_CACHE="false", MATHLIB_NO_CACHE_ON_UPDATE="1", PYTHONDONTWRITEBYTECODE="1",
                     QATLIB_STAGE_DEADLINE=str(self.plan.deadline))
        self.child_env = child
        self.data["cache"] = {"status": "private_source_build", "remote_reads": False,
                              "remote_writes": False, "reused_artifacts": False,
                              "policy": self.scope["cache_policy"], "artifact_policy": self.scope["artifact_policy"]}
        self.data["isolation"] = {"level": "trusted_local_private_workspaces", "process_sandbox": False,
                                  "git_transports": "disabled_in_lake", "platform": sys.platform}
        workload = sum(len(_modules(project)) for project in self.projects.values())
        workload += sum(len(_modules(dep)) for dep in self.plan.downstream_packages.values())
        self.heavy = workload > config.configuration.budget.max_cold_modules
        self.data["admission"] = {"estimated_source_modules": workload,
                                  "cold_module_budget": config.configuration.budget.max_cold_modules,
                                  "heavy": self.heavy, "allow_local_heavy": self.context.allow_local_heavy}
        budget.require_local_permission(full_gate=self.heavy, allowed=self.context.allow_local_heavy)

    def _log(self, stdout, stderr):
        self.log_count += 1
        path = Path("logs") / f"{self.stage['id']}-{self.log_count:02d}.log"
        stdout, stderr = stdout or b"", stderr or b""
        limit = 32768
        prefix = b"[earlier output omitted]\n" if len(stdout) + len(stderr) + 1 > limit else b""
        data = prefix + (stdout[-limit:] + b"\n" + stderr[-limit:])[-(limit - len(prefix)):]
        _private_write(self.root / path, data)
        self.stage.setdefault("logs", []).append(path.as_posix())
        self.stage["log_ref"] = path.as_posix()

    def lake(self, side, *args, no_build=False):
        _remaining(self.plan.deadline)
        root = self.roots[side]
        command = [str(self.installed.lake), "--no-cache", "--no-ansi"]
        if side == "downstream":
            command += ["--packages", str(self.override)]
        if no_build:
            command.append("--no-build")
        command += args
        effective = {**self.child_env, **{key: value for key, value in self.runtime.items() if
                                        key.startswith("QATLIB_") and key != "QATLIB_HOME"}}
        command = workspace._backend_command(command, effective, building=True, require_limits=self.heavy,
                                             allow_local_heavy=self.context.allow_local_heavy)
        with workspace._windows_job_scope(effective, building=True) as (attach, cleanup):
            try:
                result = supervisor.run(command, cwd=root, env=self.child_env, capture_output=True,
                                        module_timeout=float(self.runtime["QATLIB_MODULE_TIMEOUT"]),
                                        process_callback=attach, cleanup_callback=cleanup, abort=self.verify_lease)
            except subprocess.TimeoutExpired as error:
                self._log(error.stdout, error.stderr)
                raise
        self._log(result.stdout, result.stderr)
        result.check_returncode()
        self.verify_locks()
        return result.stdout

    def verify_version(self):
        command = [str(self.installed.lake), "--version"]
        result = supervisor.run(command, cwd=self.roots["upstream"], env=self.child_env, capture_output=True,
                                check=True, abort=self.verify_lease)
        self._log(result.stdout, result.stderr)
        match = re.search(rb"\(Lean version (4\.(\d+)\.\d+(?:-[A-Za-z0-9.-]+)?)\)", result.stdout)
        if not match or int(match[2]) < 35 or match[1].decode() != self.plan.upstream.toolchain.split(":v", 1)[1]:
            raise SimulationError("toolchain_missing", "expected the pinned Lake release with native --packages (Lean 4.35+)", 78)

    def verify_graph(self, side):
        root = self.roots[side]
        stdout = self.lake(side, "env", sys.executable, "-I", "-S", "-c",
                           "import os, sys; sys.stdout.buffer.write(os.environ['LEAN_PATH'].encode('utf-8'))")
        paths = [(root / path).resolve() for path in stdout.decode("utf-8").split(os.pathsep) if path]
        expected = [root]
        dep_roots = {}
        for name, dep in self.dependencies[side].items():
            repo = root / ".lake/packages" / name
            dep_roots[name] = repo / dep.subdir
            commit = _git(repo, self.context.env, self.plan.deadline, "rev-parse", "HEAD").decode().strip()
            if commit != dep.view.tree.commit:
                _graph(f"Lake loaded a different revision for {name}", package=name)
        if side == "downstream":
            dep_roots[self.data["dependency"]["package"]] = self.roots["upstream"]
        expected += list(dep_roots.values())
        actual = [(path, next((pkg for pkg in sorted(expected, key=lambda p: -len(p.parts))
                               if path.is_relative_to(pkg / ".lake/build")), None))
                  for path in paths if not path.is_relative_to(self.installed.root)]
        if len(actual) != len(expected) or {pkg for _, pkg in actual} != set(expected):
            _graph(f"Lake resolved an unexpected reachable package graph on the {side} side",
                   expected=sorted(str(path) for path in expected), actual=sorted(str(path) for path in paths))
        return {"packages": {name: str(path) for name, path in dep_roots.items()},
                "lean_path": [str(path) for path in paths]}

    def build(self, side):
        if side == "upstream":
            self.verify_version()
        graph = self.verify_graph(side)
        targets = self.scope[side + "_targets"]
        self.lake(side, "build", *targets)
        return {"targets": targets, "resolved_graph": graph, "artifact_origin": "private_build"}

    def interface(self):
        root = self.roots["downstream"]
        candidate = self.roots["upstream"]
        candidate_modules = _modules(self.plan.upstream)
        provider = self.data["dependency"]
        results = []
        for rel in self.scope["probes"]:
            probe = smoke.validate_probe(root, Path(rel))
            stdout = self.lake("downstream", "setup-file", rel, no_build=True)
            try:
                imports = _decode(stdout)["importArts"]
                if not isinstance(imports, dict):
                    raise ValueError("invalid import artifact map")
            except (ValueError, KeyError, TypeError) as error:
                raise SimulationError("provider_not_proven", f"Lake returned no import artifacts for {rel}") from error
            found = {}
            for name, artifacts in imports.items():
                if name not in candidate_modules:
                    continue
                try:
                    olean = (root / artifacts[0][0]).resolve(strict=True)
                except (IndexError, TypeError, OSError) as error:
                    raise SimulationError("provider_not_proven", f"missing built .olean for {name} in {rel}") from error
                if not olean.is_relative_to(candidate / ".lake/build") or olean.suffix != ".olean":
                    raise SimulationError("provider_not_proven", f"wrong .olean provider for {name}: {olean}")
                source = candidate_modules[name]
                payload = self.plan.upstream.content(source, self.context, self.plan.deadline)
                if _regular(candidate / source) != payload:
                    raise SimulationError("source_mismatch", f"candidate source changed after planning: {source}")
                found[name] = {"olean": str(olean), "source": source, "source_sha256": _sha(payload)}
            if not found:
                raise SimulationError("provider_not_proven", f"probe did not load a candidate module: {rel}")
            self.lake("downstream", "lean", str(probe), no_build=True)
            results.append({"probe": rel, "modules": found})
        provider["resolved_provider"] = {"root": str(candidate), "probes": results,
                                         "source_digest": self.plan.upstream.view.digest()}
        provider["verified"] = True
        return results

    def gates(self, kind):
        results = []
        for gate in self.scope[kind]:
            side, driver, targets = (gate[field] for field in ("package_side", "driver", "targets"))
            self.verify_graph(side)
            if "path" in gate and _sha(_regular(self.roots[side] / gate["path"])) != gate["sha256"]:
                raise SimulationError("source_mismatch", f"changed gate driver: {gate['path']}")
            try:
                if driver == "lean":
                    output = self.lake(side, "lean", gate["path"])
                elif driver == "test":
                    output = self.lake(side, "test", "--", *targets)
                else:
                    output = self.lake(side, "lint", "--", *targets)
            except subprocess.CalledProcessError as error:
                error.category = "axiom_policy" if kind == "axiom_audit" else "extra_gate_failed"
                raise
            result = {**gate, "status": "passed"}
            if kind == "axiom_audit" and (count := re.search(rb"AXIOM_AUDIT_OK declarations=(\d+)", output or b"")):
                result["audited_declarations"] = int(count[1])
            results.append(result)
        return results

    def verify_final_sources(self):
        skipped = set(self.data["skipped_nonbuild_symlinks"])
        projects = [(side, self.repos[side], project) for side, project in self.projects.items()]
        for side, deps in self.dependencies.items():
            projects.extend((f"{side}/{name}", self.roots[side] / ".lake/packages" / name, dep) for name, dep in deps.items())
        for side, root, project in projects:
            for rel in sorted(project.view.paths()):
                _remaining(self.plan.deadline)
                path = root / rel
                if link := project.view.tree.symlinks.get(rel):
                    if path.relative_to(self.work).as_posix() in skipped:
                        same = not os.path.lexists(path)
                    else:
                        actual = os.readlink(path) if path.is_symlink() else None
                        same = actual == link.filesystem_target()
                elif rel in project.view.edits:
                    mode, data = project.view.edits[rel]
                    same = _regular(path, mode) == data
                else:
                    mode, digest = project.view.tree.entries[rel]
                    data = _regular(path, mode)
                    same = (hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest() == digest
                            if project.view.tree.commit else _sha(data) == digest)
                if not same:
                    raise SimulationError("source_mismatch", f"{side} source changed during execution: {rel}")
            for rel, edit in project.view.edits.items():
                if edit is None and os.path.lexists(root / rel):
                    raise SimulationError("retirement_residue", f"{side} removed file reappeared: {rel}")
        self.verify_locks()

    def recycle(self):
        from qatlib.env import trash
        self.verify_final_sources()
        # Keep the trash location private on freedesktop hosts. Windows and
        # macOS use the operating system's native component.
        trash_env = {"XDG_DATA_HOME": str(self.root / "recycle")} if sys.platform.startswith("linux") else None
        try:
            trash.trash(self.work, trash_env)
        except trash.TrashError as error:
            raise SimulationError("cleanup_required", str(error)) from error
        self.data["cleanup"] = {"status": "recycled", "retained": ["receipt.json", "logs"]}
        self.writes("qatlib", self.root / "recycle" if trash_env else "operating system recycle bin", "temporary work recycled")

    def execute(self):
        error = None
        created = False
        try:
            _remaining(self.plan.deadline)
            if self.context.require_process_isolation:
                raise SimulationError("isolation_unavailable", "this runner has private workspaces without a filesystem or network sandbox")
            _state_home(replace(self.context, env=self.env), self.plan.source_trees())
            self.root.mkdir(mode=0o700, parents=True)
            created = True
            self.data["run_id"] = self.run_id
            self.data["run_root"] = str(self.root)
            self.writes("qatlib", self.work, "private Git, Lake and retirement state")
            self.writes("qatlib", self.root / "logs", "stage diagnostics")
            _private_write(self.work / "owner.json", _json({"pid": os.getpid(), "run_id": self.run_id,
                                                           "plan_digest": self.plan.plan_digest,
                                                           "on_interruption": "cleanup_required"}))
            self.step("snapshot", self.snapshot)
            if self.data["mode"] == "overlay":
                self.step("overlay", self.overlay)
            self.step("retire", self.retire)
            self.step("dependencies", self.materialize_dependencies)
            self.step("conflicts", lambda: _conflict_scan(self.projects, self.roots, self.scope, self.plan.deadline))

            def first_build():
                self.prepare_runtime()
                self.writes("qatlib", pool_paths(self.runtime)[2], "local admission lease")
                with admission.waiting(self.context.wait_admission), workspace._pool_scope(
                        self.runtime, building=True, check_headroom=True) as self.verify_lease:
                    self.step("upstream_build", lambda: self.build("upstream"))
                    self.step("downstream_build", lambda: self.build("downstream"))
                    self.step("interface", self.interface)
                    self.step("axioms", lambda: self.gates("axiom_audit"))
                    if self.scope["extra_gates"]:
                        self.step("extra_gates", lambda: self.gates("extra_gates"))

            # Attribute admission or toolchain errors to the first build. The
            # lease covers all Lake children, including non-build resolution.
            self.stage = next(stage for stage in self.data["stages"] if stage["id"] == "upstream_build")
            started = time.monotonic()
            try:
                first_build()
            except SIMULATION_FAILURES as failure:
                if self.stage["status"] == "not_run":
                    if isinstance(failure, admission.ResourceBusy) and time.monotonic() >= self.plan.deadline:
                        failure = subprocess.TimeoutExpired("simulation admission", 0)
                    _, category, _, _ = _failure_info(failure)
                    self.stage.update(status="failed", category=category, elapsed_ms=int((time.monotonic() - started) * 1000))
                raise failure
            self.step("cleanup", self.recycle)
        except SIMULATION_FAILURES as failure:
            error = failure
            if created:
                self.data["cleanup"] = {"status": "retained_for_diagnosis", "path": str(self.root),
                                        "recovery_required": self.stage is None or self.stage["id"] == "cleanup"}
            else:
                return failed_preflight(error)
        code = _failure_info(error)[0] if error else 0
        self.writes("qatlib", self.root / "receipt.json", "simulation evidence")
        receipt = _receipt(self.data, "cancelled" if code in (130, 143) else "failed" if code else "passed", code, error)
        try:
            temp = self.root / "receipt.pending"
            _private_write(temp, _json(receipt) + b"\n")
            temp.replace(self.root / "receipt.json")
        except OSError as failure:
            receipt["diagnostics"].append({"severity": "error", "category": "cleanup_required", "detail": str(failure)})
            if not code:
                receipt.update(status="failed", exit_code=1)
        return receipt


def run_simulation(plan, context=None):
    """Execute exactly the frozen inputs and return the persisted simulation receipt."""
    return _Run(plan, context or SimulationContext()).execute()
