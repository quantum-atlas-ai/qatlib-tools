"""Heuristic warm-cache accounting for exact, already verified native archives.

The receipt is written only after restore_repository validates all native
artifact hashes and registers the full exact revision/input-tree mapping.
This is admission evidence, not a Lean validation result; Lake still checks
native dependency hashes and actual imports at execution.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import tempfile
import os

HASH = re.compile(r"[0-9a-f]{16}")
ARCHIVE = re.compile(r"[0-9a-f]{16}\.ltar")
REV = re.compile(r"[0-9a-f]{40}")
PACKAGE = re.compile(r"[A-Za-z0-9_.-]+")


def _digest(rows):
    return hashlib.sha256(json.dumps(rows, separators=(",", ":"), sort_keys=True).encode()).hexdigest()


def _path(cache: Path, package: str, revision: str) -> Path:
    if not PACKAGE.fullmatch(package) or package in (".", "..") or not REV.fullmatch(revision):
        raise ValueError("invalid native revision receipt identity")
    return cache / "qatlib-verified-revisions" / package / (revision + ".json")


def _rows(raw: bytes):
    lines = [json.loads(line) for line in raw.splitlines() if line.strip()]
    if not lines or not isinstance(lines[0], str):
        return None
    rows = lines[1:]
    if not rows or any(not isinstance(row, list) or len(row) != 2
                       or not isinstance(row[0], str) or not HASH.fullmatch(row[0])
                       or not isinstance(row[1], str) or not ARCHIVE.fullmatch(row[1])
                       for row in rows):
        return None
    if len({row[0] for row in rows}) != len(rows):
        return None
    return sorted(rows)


def _safe_directory(path: Path) -> bool:
    from .workspace import redirected_directory
    return not redirected_directory(path) and path.is_dir()


def record(cache: Path, package: str, revision: str, toolchain: str, manifest: Path) -> bool:
    """Retain exact native mapping after successful verified restoration."""
    try:
        rows = _rows(manifest.read_bytes())
    except (OSError, ValueError, TypeError):
        return False
    if rows is None:
        return False  # historic per-file descriptors are not native archives
    dest = _path(cache, package, revision)
    payload = {"format": 1, "package": package, "revision": revision,
               "toolchain": toolchain, "rows": rows, "rows_sha256": _digest(rows)}
    temp = None
    try:
        # A heuristic receipt must not write through an unexpected junction
        # or symlink, nor turn a valid cache restore into a new hard gate.
        for directory in (dest.parent.parent, dest.parent):
            directory.mkdir(exist_ok=True)
            if not _safe_directory(directory):
                return False
        with tempfile.NamedTemporaryFile(dir=dest.parent, mode="w", encoding="utf-8", delete=False) as stream:
            temp = Path(stream.name)
            json.dump(payload, stream, separators=(",", ":"))
            stream.write("\n")
        os.replace(temp, dest)
        return True
    except OSError:
        return False
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def _regular_nonempty(path: Path) -> bool:
    return not path.is_symlink() and path.is_file() and path.stat().st_size > 0


def is_complete(cache: Path, package: str, revision: str, toolchain: str,
                expected_modules: int | None) -> bool:
    if expected_modules is None or expected_modules <= 0:
        return False
    try:
        if not all(_safe_directory(root) for root in (
                cache, cache / "artifacts", cache / "outputs", cache / "outputs" / package)):
            return False
        p = _path(cache, package, revision)
        if not _safe_directory(p.parent.parent) or not _safe_directory(p.parent) or not _regular_nonempty(p):
            return False
        data = json.loads(p.read_text())
        rows = data["rows"]
        if (data.get("format") != 1 or data.get("package") != package
            or data.get("revision") != revision or data.get("toolchain") != toolchain
            or len(rows) != expected_modules or data.get("rows_sha256") != _digest(rows)):
            return False
        if _rows(('"native"\n' + "\n".join(json.dumps(r) for r in rows)).encode()) != rows:
            return False
        for dep, archive in rows:
            artifact = cache / "artifacts" / archive
            mapping = cache / "outputs" / package / (dep + ".json")
            if not _regular_nonempty(artifact) or not _regular_nonempty(mapping):
                return False
            description = json.loads(mapping.read_text()).get("data")
            if isinstance(description, dict):
                if "l" in description and "ltar" in description and description["l"] != description["ltar"]:
                    return False
                description = description.get("l", description.get("ltar"))
            if description != archive:
                return False
        return True
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return False
