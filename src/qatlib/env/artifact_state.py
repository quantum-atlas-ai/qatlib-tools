"""Lake output mappings and local evidence for exact-revision cache reuse."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess

from qatlib.lean.source import LEAN_ID_REST, mask_comments

from qatlib.env.admission import CacheError

ARTIFACT = re.compile(r"[0-9a-fA-F]{16}(?:\.[A-Za-z0-9._-]*)?\Z")
INPUT_HASH = re.compile(r"[0-9a-fA-F]{16}\Z")
MODULE_HEADER = re.compile(r"^\s*module(?!" + LEAN_ID_REST + ")")
SOURCE_PATHS = ("*.lean", "lakefile.toml", "lakefile.lean", "lake-manifest.json",
                "lean-toolchain", "lake-cache.toml", "qatlib.toml", ":(exclude).lake/**")


def artifact_name(value):
    if type(value) is int and 0 <= value < 2 ** 64:
        return f"{value:016x}.art"
    if isinstance(value, str) and ARTIFACT.fullmatch(value):
        suffix = value[16:]
        return value[:16].lower() + (suffix if suffix != "." else "")
    raise ValueError("unsafe artifact descriptor")


def descriptors(value):
    if value is None or isinstance(value, bool):
        return
    if isinstance(value, (list, dict)):
        for item in value.values() if isinstance(value, dict) else value:
            yield from descriptors(item)
    else:
        yield artifact_name(value)


def parse_manifest(raw: bytes):
    """Read output rows, normalizing Lake's integer and hexadecimal hashes."""
    try:
        lines = [line.strip() for line in raw.decode("utf-8").splitlines() if line.strip()]
        if not lines or not isinstance(json.loads(lines[0]), str):
            raise ValueError("invalid manifest header")
        rows = {}
        artifacts = set()
        for line in lines[1:]:
            row = json.loads(line)
            if not isinstance(row, list) or len(row) < 2:
                raise ValueError("invalid mapping row")
            key, value = row[:2]
            if type(key) is int and 0 <= key < 2 ** 64:
                key = f"{key:016x}"
            if not isinstance(key, str) or not INPUT_HASH.fullmatch(key):
                raise ValueError("invalid input hash")
            key = key.lower()
            if key in rows and rows[key] != value:
                raise ValueError("conflicting mapping rows")
            rows[key] = value
            artifacts.update(descriptors(value))
        return lines[0], rows, artifacts
    except (ValueError, TypeError, RecursionError) as error:
        raise CacheError("corrupt cache manifest: invalid Lake mapping or artifact descriptor") from error


def manifest_contents(raw: bytes) -> tuple[set[str], int]:
    _header, rows, artifacts = parse_manifest(raw)
    if not rows:
        raise CacheError("corrupt cache manifest: missing mapping rows")
    return artifacts, len(rows)


def output_data(path: Path):
    record = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(record, dict) and ("data" in record or "schemaVersion" in record):
        return record["data"]
    return record


def archive_descriptor(value):
    if isinstance(value, dict):
        if "l" in value and "ltar" in value and value["l"] != value["ltar"]:
            return None
        value = value.get("l", value.get("ltar"))
    if isinstance(value, str) and value.endswith(".ltar") and ARTIFACT.fullmatch(value):
        return artifact_name(value)
    return None


def artifact_present(path: Path) -> bool:
    from qatlib.env.workspace import redirected_directory

    try:
        return (not redirected_directory(path) and path.is_file()
                and path.stat().st_size > 0 and os.access(path, os.R_OK))
    except OSError:
        return False


def local_olean_issues(olean: Path, source: Path | None):
    if not artifact_present(olean):
        yield "missing_local_olean", olean
    server = olean.with_suffix(".olean.server")
    if source is not None and not artifact_present(server):
        try:
            if MODULE_HEADER.match(mask_comments(source.read_text(encoding="utf-8-sig"))):
                yield "missing_local_server_olean", server
        except (OSError, ValueError):
            yield "lean_source_unreadable", source


def output_issues(value, artifacts):
    """Yield shared mapping completeness checks with diagnostic categories."""
    categorized = {}
    if isinstance(value, dict) and ("o" in value or (value.get("m") is True and not archive_descriptor(value))):
        parts = value.get("o", [])
        if not isinstance(parts, list):
            yield "invalid_output_mapping", None
            return
        if not parts:
            yield "missing_olean_descriptor", None
        if value.get("m", len(parts) > 1) is True and len(parts) < 2:
            yield "missing_server_olean_descriptor", None
        for part, code in zip(parts, ("missing_cache_olean", "missing_cache_server_olean")):
            try:
                categorized[artifact_name(part)] = code
            except ValueError:
                pass
    try:
        for name in sorted(set(descriptors(value))):
            if not artifact_present(artifacts / name):
                yield categorized.get(name, "missing_cache_artifact"), name
    except (ValueError, RecursionError):
        yield "invalid_artifact_descriptor", None


def native_module_count(project: Path) -> int | None:
    """Count declared library sources, including aggregates and optional libraries.

    Native mappings carry input hashes, not module names. Counts screen out
    partial coverage; only Lake can validate actual input hashes at execution.
    """
    from qatlib.env.budget import _sources
    from qatlib.project.lake import lake_config

    try:
        config = lake_config(project)
        modules = set()
        for library in config.get("lean_lib", []):
            base = project / library.get("srcDir", config.get("srcDir", "."))
            if not base.resolve().is_relative_to(project.resolve()):
                return None
            roots = library.get("roots", [library["name"]])
            globs = library.get("globs", [g for root in roots for g in (root, root + ".+")])
            if not isinstance(globs, list) or not globs:
                return None
            for glob in globs:
                recursive, direct = glob.endswith(".+"), glob.endswith(".*")
                name = glob[:-2] if recursive or direct else glob
                if not name or any(not part or "/" in part or "\\" in part for part in name.split(".")):
                    return None
                location = base.joinpath(*name.split("."))
                if not location.resolve().is_relative_to(base.resolve()):
                    return None
                if recursive:
                    modules.update(_sources(location))
                elif direct:
                    modules.update(file for file in location.glob("*.lean") if file.is_file())
                elif location.with_suffix(".lean").is_file():
                    modules.add(location.with_suffix(".lean"))
        return len(modules) or None
    except (AttributeError, OSError, TypeError, KeyError, ValueError):
        return None


def complete_manifest(path, cache, *, registered_as=None, digest=None, native_root=None):
    from qatlib.env.workspace import redirected_directory

    try:
        if any(redirected_directory(directory) for directory in (cache, cache / "artifacts", path.parent)) \
                or not artifact_present(path):
            return False
        raw = path.read_bytes()
        if digest is not None and hashlib.sha256(raw).hexdigest() != digest:
            return False
        _header, rows, names = parse_manifest(raw)
        if not any(name.endswith((".olean", ".ltar")) for name in names):
            return False
        if native_root is not None and any(name.endswith(".ltar") for name in names):
            # A usable subset may still be offered to Lake for restoration.
            # It cannot mark a whole package warm for admission and doctor.
            if len(rows) != native_module_count(native_root) or not all(
                    archive_descriptor(value) for value in rows.values()):
                return False
            if registered_as is None:
                registered_as = native_root.name.strip("«»")
        if any(issue for value in rows.values() for issue in output_issues(value, cache / "artifacts")):
            return False
        if registered_as is not None:
            scope = cache / "outputs" / registered_as
            if redirected_directory(scope.parent) or redirected_directory(scope):
                return False
            for key, data in rows.items():
                record = scope / (key + ".json")
                if not artifact_present(record):
                    return False
                registered = output_data(record)
                if registered != data:
                    # A local build can expand a string descriptor to include
                    # individual artifacts while retaining the exact native archive.
                    if native_root is None or not isinstance(data, str) or archive_descriptor(registered) != data:
                        return False
        return True
    except (OSError, ValueError, KeyError, TypeError):
        return False


def restored_revision_manifest(project, name, revision, cache):
    """Bind a restored dependency mapping to the active lock, toolchain and cache."""
    digest = hashlib.sha256()
    for value in (name.encode(), revision.encode(), os.fsencode(cache.resolve()),
                  (project / "lean-toolchain").read_bytes(),
                  (project / "lake-manifest.json").read_bytes()):
        digest.update(value + b"\0")
    return project / ".lake" / ("qatlas-dependency-cache-" + digest.hexdigest() + ".jsonl")


def _clean_inputs(root):
    from qatlib.project.git_identity import assert_clean_git_sources

    try:
        assert_clean_git_sources(root, SOURCE_PATHS, reject_untracked=True, ignored_paths=SOURCE_PATHS,
                                 derived_prefixes=(b".lake/",))
        return True
    except (OSError, ValueError, subprocess.CalledProcessError):
        return False


def root_candidate(project, env, *, require_native_coverage=False):
    from qatlib.env.prepare import identity, skip_root_cache
    from qatlib.env.workspace import package_name

    candidate = project / ".lake/qatlas-root-cache.jsonl"
    if not env.get("LAKE_CACHE_DIR") or skip_root_cache(env):
        return "none", candidate
    state = project / ".lake/qatlas-root-cache-kind.json"
    try:
        if not artifact_present(candidate) or not artifact_present(state):
            return "none", candidate
        receipt = json.loads(state.read_text(encoding="utf-8"))
        kind, digest = receipt["kind"], receipt["sha256"]
        if (kind in {"exact", "ancestor"} and re.fullmatch(r"[0-9a-f]{64}", digest)
                and receipt["identity"] == identity(project, env)
                and complete_manifest(candidate, Path(env["LAKE_CACHE_DIR"]),
                                      registered_as=receipt.get("scope", package_name(project)).strip("«»"),
                                      digest=digest, native_root=project if require_native_coverage else None)
                and (kind != "exact" or _clean_inputs(project))):
            return kind, candidate
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return "none", candidate


def package_cache_warm(project: Path, package_root: Path, env) -> bool:
    """Estimate warmth from a matching lock and complete, readable artifacts."""
    from qatlib.env.diagnostics import toolchain_prefix
    from qatlib.env.workspace import cache_directory, manifest, package_name, redirected_directory

    try:
        cache = cache_directory(project, env)
    except (OSError, ValueError):
        return False
    if cache is None:
        return False
    env = {**env, "LAKE_CACHE_DIR": str(cache)}
    if package_root.resolve() == project.resolve():
        if root_candidate(project, env, require_native_coverage=True)[0] == "exact":
            return True
        try:
            from qatlib.project.inheritance import git
            scope = package_name(project).strip("«»")
            revisions = cache / "revisions" / scope
            if not revisions.is_dir() or redirected_directory(revisions) or redirected_directory(revisions.parent):
                return False
            result = git(project, "rev-parse", "--verify", "HEAD^{commit}")
            revision = result.stdout.decode().strip() if result.returncode == 0 else ""
            return bool(revision and re.fullmatch(r"[0-9a-f]{40}", revision) and complete_manifest(
                revisions / (revision + ".jsonl"), cache,
                registered_as=scope, native_root=project) and _clean_inputs(project))
        except (OSError, ValueError, KeyError, subprocess.SubprocessError):
            return False
    if not package_root.is_dir():
        return False
    name = package_root.name
    try:
        entry = next((item for item in manifest(project)["packages"]
                      if item.get("name", "").strip("«»") == name), {})
        revision = entry.get("rev", "")
        if entry.get("type", "git") != "git" or not re.fullmatch(r"[0-9a-f]{40}", revision):
            return False
        caches = [cache]
        lock = project / "lean-toolchain"
        if lock.is_file():
            caches.append(toolchain_prefix(env.get("ELAN_TOOLCHAIN") or lock.read_text().strip(), env) / "lake/cache")
        candidates = [(cache / "revisions" / name / (revision + ".jsonl"), cache, None) for cache in caches]
        if lock.is_file():
            candidates.insert(0, (restored_revision_manifest(project, name, revision, cache), cache, name))
        warm = any(complete_manifest(mapping, store, registered_as=scope, native_root=package_root)
                   for mapping, store, scope in candidates)
        if not warm and lock.is_file():
            # Earlier clients wrote verified native receipts outside revisions/.
            # Check the exact lock, toolchain, registered outputs and artifacts.
            from qatlib.env.native_revision import is_complete
            for store in dict.fromkeys(caches):
                if not (store / "qatlib-verified-revisions" / name / (revision + ".json")).is_file():
                    continue
                if is_complete(store, name, revision, lock.read_text().strip(), native_module_count(package_root)):
                    warm = True
                    break
        if warm:
            from qatlib.project.git_identity import assert_clean_git_sources
            assert_clean_git_sources(package_root, SOURCE_PATHS, expected_head=revision,
                                     reject_untracked=True, ignored_paths=SOURCE_PATHS,
                                     derived_prefixes=(b".lake/",))
            return True
    except (OSError, ValueError, TypeError, subprocess.CalledProcessError):
        return False
    return False
