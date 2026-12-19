"""Local-only recovery of completed root modules, independent of CI checkouts.

These checkpoints are deliberately separate from Lake revision manifests.  A
failed build may produce useful modules but can never certify a publishable
revision.  Exact input fingerprints and Lake's own traces protect restoration.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import time
import zipfile

SCHEMA = 1
MAX_AGE = 7 * 86400
MAX_BYTES = 32 * 1024 ** 3
_PUBLISHED_ARCHIVE = re.compile(r"[0-9a-f]{64}\.zip\Z")
_STAGING_ARCHIVE = re.compile(r"checkpoint-[a-z0-9_]{8}\.zip\Z")


def add_save_options(command):
    """Expose the same opt-in save policies on both supervised build entry points."""
    checkpoints = command.add_mutually_exclusive_group()
    checkpoints.add_argument("--checkpoint-on-failure", action="store_true",
                             help="only archive interrupted or failed work")
    checkpoints.add_argument("--no-checkpoint-save", action="store_true",
                             help="skip saving ZIPs for in-place retries without changing Lake cache settings")


def save_options(args) -> dict[str, bool]:
    """Leave existing callers and the default save-on-every-outcome policy intact."""
    if args.no_checkpoint_save:
        return {"save_checkpoint": False}
    if args.checkpoint_on_failure:
        return {"checkpoint_on_failure": True}
    return {}


def published_archive(name: str) -> bool:
    return bool(_PUBLISHED_ARCHIVE.fullmatch(name))


def _text_digest(path: Path) -> str:
    """Apply Lake's CRLF-to-LF rule to source and configuration inputs."""
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def _stream_digest(source, destination=None) -> str:
    """Hash the exact bytes being copied, with bounded memory per entry."""
    value = hashlib.sha256()
    for chunk in iter(lambda: source.read(1024 * 1024), b""):
        value.update(chunk)
        if destination is not None:
            destination.write(chunk)
    return value.hexdigest()


def _artifact_digest(path: Path) -> str:
    with path.open("rb") as stream:
        return _stream_digest(stream)


def _carry_forward(old, checksums, new=None, metadata=None, replaced=()):
    """Verify even superseded entries. Never publish the new ZIP on a mismatch."""
    for relative, expected in checksums.items():
        if Path(relative).is_absolute() or ".." in Path(relative).parts:
            raise ValueError("unsafe path in local checkpoint")
        with old.open(relative) as source:
            if new is not None and relative not in replaced:
                with new.open(relative, "w", force_zip64=old.getinfo(relative).file_size >= 2**30) as target:
                    actual = _stream_digest(source, target)
                metadata["files"][relative] = actual
            else:
                actual = _stream_digest(source)
        if actual != expected:
            raise ValueError(f"corrupt local checkpoint artifact: {relative}")


def source_roots(project: Path) -> list[Path]:
    """Find root and test source directories declared by the root Lake package."""
    from qatlib.project.lake import lake_config
    config = lake_config(project)
    roots = [project]
    for kind in ("lean_lib", "lean_exe"):
        for target in config.get(kind, []):
            root = (project / target.get("srcDir", ".")).resolve()
            if not root.is_relative_to(project.resolve()):
                raise ValueError("source directory outside the project is unsupported")
            if root not in roots:
                roots.append(root)
    return roots


def local_identity(project: Path) -> str:
    """Fingerprint actual root sources and dependency lock without a checkout path."""
    project = project.resolve()
    from qatlib.project.lake import lake_config
    config = lake_config(project)
    inputs = {project / name for name in ("lakefile.toml", "lakefile.lean", "qatlib.toml",
                                         "lean-toolchain", "lake-manifest.json")}
    for kind in ("lean_lib", "lean_exe"):
        for target in config.get(kind, []):
            root = project / target.get("srcDir", ".")
            name = target.get("name", "")
            # Libraries can use namespace globs or srcDir; include all Lean
            # sources in dedicated source roots, but never .lake dependencies.
            scan = root / name.replace(".", "/")
            if root != project:
                scan = root
            if scan.is_dir():
                inputs.update(scan.rglob("*.lean"))
            aggregate = root / (name.replace(".", "/") + ".lean")
            if aggregate.is_file():
                inputs.add(aggregate)
    # Include local imported files outside target namespaces too. Prune build
    # and VCS directories before walking, including enormous dependency trees.
    for directory, folders, files in os.walk(project):
        folders[:] = [name for name in folders if name not in {".lake", ".git", ".agent-tasks", ".venv"}
                      and not (Path(directory) / name).is_symlink()]
        inputs.update(Path(directory) / name for name in files if name.endswith(".lean"))
    digest = hashlib.sha256()
    for path in sorted(inputs):
        if path.is_symlink():
            raise ValueError(f"refusing symlinked checkpoint input: {path}")
        digest.update(path.relative_to(project).as_posix().encode() + b"\0")
        digest.update((_text_digest(path) if path.is_file() else "absent").encode() + b"\0")
    return digest.hexdigest()


def _pool(env: dict[str, str]) -> Path:
    from qatlib.project.git import redirected_directory

    raw = env.get("LAKE_CACHE_DIR", "").strip()
    if not raw:
        raise ValueError("local checkpoint requires LAKE_CACHE_DIR")
    cache = Path(raw).expanduser()
    if redirected_directory(cache):
        raise ValueError(f"refusing symlinked cache storage: {cache}")
    cache.mkdir(parents=True, exist_ok=True)
    # os.access alone reports writable for root even when a fixture is 0500.
    if not cache.stat().st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH):
        raise PermissionError(f"cache is not writable: {cache}")
    pool = cache / "checkpoints"
    if redirected_directory(pool):
        raise ValueError(f"refusing symlinked checkpoint storage: {pool}")
    pool.mkdir(exist_ok=True)
    return pool


def _source(project: Path, relative: Path, roots: list[Path]) -> Path | None:
    for root in roots:
        source = root / relative.with_suffix(".lean")
        if source.is_file():
            return source
    return None


def has_new_trace(project: Path, since_ns: int) -> bool:
    """Screen automatic captures only. No prior archive is opened or certified."""
    lean = project / ".lake/build/lib/lean"
    for trace in lean.rglob("*.trace"):
        if trace.stat().st_mtime_ns >= since_ns:
            return True
    return False


def _completed(project: Path, since_ns: int | None = None) -> list[dict]:
    build = project / ".lake/build"
    lean = build / "lib/lean"
    roots = source_roots(project)
    modules = []
    for trace in sorted(lean.rglob("*.trace")):
        if since_ns is not None and trace.stat().st_mtime_ns < since_ns:
            continue
        relative = trace.relative_to(lean)
        source = _source(project, relative, roots)
        if source is None or source.is_symlink():
            continue
        try:
            data = json.loads(trace.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        dep_hash = data.get("depHash") if isinstance(data, dict) else None
        if not isinstance(dep_hash, str) or not dep_hash:
            continue
        # Lake only writes the trace after a successful lean invocation.  An
        # older trace left behind by an interrupted rebuild is not completion.
        required = [lean / relative.with_suffix(ext) for ext in (".olean", ".ilean")]
        required.append(build / "ir" / relative.with_suffix(".c"))
        if not all(path.is_file() and not path.is_symlink() for path in required):
            continue
        if trace.stat().st_mtime_ns < source.stat().st_mtime_ns:
            continue
        files = [trace]
        for directory in (lean, build / "ir"):
            prefix = directory / relative.with_suffix("")
            files.extend(path for path in prefix.parent.glob(prefix.name + ".*")
                         if path.is_file() and not path.is_symlink() and path != trace
                         and not path.name.endswith(".setup.json"))
        modules.append({"source": source.relative_to(project).as_posix(),
                        "source_sha256": _text_digest(source), "dep_hash": dep_hash,
                        "files": sorted(set(files))})
    return modules


def capture(project: Path, env: dict[str, str], *, since_ns: int | None = None) -> dict:
    """Save completed modules after success, failure or cancellation; never build."""
    from qatlib.env.singleflight import key_lock, shared_lock

    pool = _pool(env)
    project = Path(project).resolve()
    identity = local_identity(project)
    deadline = env.get("QATLIB_STAGE_DEADLINE")
    deadline = float(deadline) if deadline else None
    with shared_lock(pool / ".fetch.lock", deadline=deadline), key_lock(pool, identity, deadline=deadline):
        result = _capture(project, pool, identity, since_ns=since_ns)
    try:
        collect(pool, env, apply=True, blocking=False)
    except BlockingIOError:
        # A concurrent reader/writer still owns the pool. The next capture or
        # scheduled workspace GC will retry retention.
        pass
    return result


def _capture(project: Path, pool: Path, identity: str, *, since_ns: int | None = None) -> dict:
    modules = _completed(project, since_ns)
    previous_path = pool / (identity + ".zip")
    previous = None
    if previous_path.is_symlink():
        raise ValueError(f"refusing symlinked local checkpoint: {previous_path}")
    if previous_path.is_file():
        try:
            with zipfile.ZipFile(previous_path) as archive:
                previous = json.loads(archive.read("checkpoint.json"))
                if previous.get("schema") != SCHEMA or previous.get("identity") != identity \
                        or previous.get("local_only") is not True:
                    raise ValueError("local checkpoint identity/schema mismatch")
                if not modules:
                    _carry_forward(archive, previous["files"])
        except (zipfile.BadZipFile, KeyError, json.JSONDecodeError) as error:
            raise ValueError(f"corrupt local checkpoint: {previous_path}") from error
    if not modules:
        return {"identity": identity, "modules": len(previous["modules"]) if previous else 0,
                "new_modules": 0, "local_only": True}
    metadata = {"schema": SCHEMA, "identity": identity, "local_only": True,
                "created": time.time(), "modules": [], "files": {}}
    # The final path is atomically replaced; readers never observe a partial zip.
    with tempfile.NamedTemporaryFile(prefix="checkpoint-", suffix=".zip", dir=pool, delete=False) as temporary:
        temporary_path = Path(temporary.name)
    try:
        with zipfile.ZipFile(temporary_path, "w", compression=zipfile.ZIP_STORED) as archive:
            new_paths = {path.relative_to(project / ".lake/build").as_posix()
                         for module in modules for path in module["files"]}
            if previous:
                # Keep previously confirmed modules when a later retry only
                # finishes a few more. New output bytes win on overlapping paths.
                new_sources = {module["source"] for module in modules}
                metadata["modules"] = [module for module in previous["modules"]
                                       if module["source"] not in new_sources]
                with zipfile.ZipFile(previous_path) as old:
                    _carry_forward(old, previous["files"], archive, metadata, new_paths)
            for module in modules:
                paths = module.pop("files")
                for path in paths:
                    relative = path.relative_to(project / ".lake/build").as_posix()
                    if relative in metadata["files"]:
                        continue
                    info = zipfile.ZipInfo.from_file(path, relative)
                    with path.open("rb") as source, archive.open(info, "w") as destination:
                        checksum = _stream_digest(source, destination)
                    # Detect a simultaneous build changing an artifact mid-copy.
                    if checksum != _artifact_digest(path):
                        raise ValueError(f"artifact changed while checkpointing: {path}")
                    metadata["files"][relative] = checksum
                metadata["modules"].append(module)
            if local_identity(project) != identity:
                raise ValueError("source inputs changed while checkpointing")
            archive.writestr("checkpoint.json", json.dumps(metadata, sort_keys=True))
        temporary_path.replace(pool / (identity + ".zip"))
    except BaseException:
        # GC recognizes orphaned temporary ZIPs. The published identity still
        # refers to the previous complete ZIP, if it exists.
        raise
    return {"identity": identity, "modules": len(metadata["modules"]),
            "new_modules": len(modules), "local_only": True}


def _restore_artifacts(archive, build: Path, metadata: dict) -> int:
    """Restore each module as a unit, leaving incompatible partial builds alone."""
    checksums = metadata["files"]
    groups = {Path(key).relative_to("lib/lean").with_suffix(""): []
              for key in checksums if key.startswith("lib/lean/") and key.endswith(".trace")}
    if len(groups) != len(metadata["modules"]):
        raise ValueError("local checkpoint module and trace counts differ")
    # Verify the entire checkpoint before materializing anything.
    for relative, expected in checksums.items():
        path = Path(relative)
        target = build / path
        if path.is_absolute() or ".." in path.parts or not target.resolve().is_relative_to(build.resolve()):
            raise ValueError("unsafe path in local checkpoint")
        if target.is_symlink():
            raise ValueError(f"refusing symlinked build artifact: {target}")
        with archive.open(relative) as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
                raise ValueError(f"corrupt local checkpoint artifact: {relative}")
        name = path.relative_to("ir" if path.parts[:1] == ("ir",) else "lib/lean")
        while name.suffix:
            name = name.with_suffix("")
            if name in groups:
                groups[name].append(relative)
                break
        else:
            raise ValueError(f"checkpoint artifact has no module trace: {relative}")
    skipped = 0
    for entries in groups.values():
        present = {key for key in entries if (build / key).exists()}
        if len(present) == len(entries):
            continue
        # A trace from the archive must never endorse a different local output.
        if any(_artifact_digest(build / key) != checksums[key] for key in present):
            skipped += 1
            continue
        for key in sorted(entries, key=lambda key: key.endswith(".trace")):
            if key in present:
                continue
            target = build / key
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as stream:
                stream.write(archive.read(key))
    return skipped


def restore(project: Path, env: dict[str, str]) -> dict:
    """Restore a verified local checkpoint into a fresh private .lake/build tree."""
    from qatlib.env.singleflight import key_lock, shared_lock

    project = Path(project).resolve()
    identity = local_identity(project)
    pool = _pool(env)
    deadline = env.get("QATLIB_STAGE_DEADLINE")
    deadline = float(deadline) if deadline else None
    with shared_lock(pool / ".fetch.lock", deadline=deadline), key_lock(pool, identity, deadline=deadline):
        return _restore(project, pool / (identity + ".zip"), identity)


def _restore(project: Path, path: Path, identity: str) -> dict:
    result = {"identity": identity, "modules": 0, "local_only": True}
    if not path.exists():
        return result
    if path.is_symlink():
        raise ValueError(f"refusing symlinked local checkpoint: {path}")
    build = project / ".lake/build"
    try:
        with zipfile.ZipFile(path) as archive:
            metadata = json.loads(archive.read("checkpoint.json"))
            if metadata.get("schema") != SCHEMA or metadata.get("identity") != identity \
                    or metadata.get("local_only") is not True:
                raise ValueError("local checkpoint identity/schema mismatch")
            for module in metadata["modules"]:
                source = project / module["source"]
                if not source.resolve().is_relative_to(project) or _text_digest(source) != module["source_sha256"]:
                    raise ValueError("local checkpoint source mismatch")
            skipped = _restore_artifacts(archive, build, metadata)
            result["modules"] = len(metadata["modules"]) - skipped
            if skipped:
                result["conflicting_modules"] = skipped
    except (zipfile.BadZipFile, KeyError, json.JSONDecodeError) as error:
        raise ValueError(f"corrupt local checkpoint: {path}") from error
    return result


def collect(pool: Path, env, *, apply=False, max_age=None, max_bytes=None, blocking=True):
    """Plan or trash expired ZIPs, then trim oldest ZIPs to the byte high water."""
    from qatlib.env.file_lock import locked_file
    from qatlib.env.workspace import remove_derived
    from qatlib.project.git import redirected_directory

    result = {"checkpoints": 0, "checkpoint_bytes": 0, "checkpoint_trash_bytes": 0}
    if redirected_directory(pool):
        raise ValueError("refusing redirected checkpoint storage")
    if not pool.is_dir():
        return result
    age = int(env.get("QATLIB_CHECKPOINT_MAX_AGE", MAX_AGE)) if max_age is None else max_age
    limit = int(env.get("QATLIB_CHECKPOINT_MAX_BYTES", MAX_BYTES)) if max_bytes is None else max_bytes
    if age < 0 or limit < 0:
        raise ValueError("checkpoint retention limits must be nonnegative")
    cutoff = time.time() - age
    lock = pool / ".fetch.lock"
    if redirected_directory(lock):
        raise ValueError("refusing redirected checkpoint lock")
    with locked_file(lock, blocking=blocking):
        entries = []
        for path in pool.iterdir():
            if not (published_archive(path.name) or _STAGING_ARCHIVE.fullmatch(path.name)) or redirected_directory(path):
                continue
            info = path.stat(follow_symlinks=False)
            if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                entries.append((info.st_mtime, path, info))
        remaining = sum(info.st_size for _, _, info in entries)
        for modified, path, info in sorted(entries):
            if modified > cutoff and remaining <= limit:
                break
            remaining -= info.st_size
            result["checkpoints"] += 1
            result["checkpoint_bytes"] += info.st_size
            if apply:
                remove_derived(path, env)
                result["checkpoint_trash_bytes"] += info.st_blocks * 512 if hasattr(info, "st_blocks") else info.st_size
    return result


def describe(project: Path, env: dict[str, str]) -> dict:
    """Explain the exact local recovery key without exposing any credentials."""
    identity = local_identity(Path(project))
    cache = Path(env["LAKE_CACHE_DIR"]).expanduser()
    path = cache / "checkpoints" / (identity + ".zip")
    return {"cache_directory": str(cache), "checkpoint": str(path),
            "checkpoint_present": path.is_file(), "identity": identity,
            "local_only": True, "publishes_revision_manifest": False}
