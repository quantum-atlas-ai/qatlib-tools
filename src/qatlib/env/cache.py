from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import time

from qatlib.env.artifact_state import archive_descriptor, output_data, parse_manifest
from qatlib.env.singleflight import key_lock, key_slot, shared_lock
from qatlib.env.workspace import cache_lock as fetch_lock
from qatlib.project.git import redirected_directory

MANIFEST_SLOTS = 64
MAX_SHARED_MANIFEST_BYTES = 16 * 1024 * 1024
_MANIFEST_CLOCK_LINE_BYTES = 42  # Two 20-digit nanosecond stamps, a space and a newline.


def cache_key(*parts: str) -> str:
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()


def write_cache_manifest(root: str | Path, entries: dict[str, str]) -> Path:
    root = Path(root); root.mkdir(parents=True, exist_ok=True)
    path = root / "qatlib-cache-manifest.json"
    path.write_text(json.dumps({"schema_version": 1, "entries": entries}, sort_keys=True, indent=2), encoding="utf-8")
    return path


def read_cache_manifest(path: str | Path) -> dict[str, str]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return dict(data.get("entries", {}))


@contextmanager
def cache_lock(root: str | Path = "."):
    with fetch_lock(Path(root)):
        yield


def cache_activity(cache: Path, *, deadline: float | None = None):
    """Keep GC and legacy writers out while allowing concurrent keyed restores."""
    return shared_lock(cache / ".fetch.lock", deadline=deadline)


def fetch_manifest(cache: Path | None, url: str, credential: str, destination: Path, fetch, *, deadline=None) -> str:
    """Share a remote result with overlapping readers in the same trust scope.

    A later invocation probes again. Fixed slots bound spool storage and large
    manifests can still be fetched using the original private destination.
    """
    if cache is None:
        return fetch(url, destination)
    started_wall = time.time_ns()
    started = time.perf_counter_ns()
    identity = cache_key(url, credential)
    slot = key_slot(identity, slots=MANIFEST_SLOTS)
    directory = cache / ".qatlib-manifests"
    entry = directory / f"{slot:02x}.jsonl"
    staged = directory / f".{slot:02x}.incoming"
    with key_lock(cache, f"manifest:{slot}", deadline=deadline):
        if any(redirected_directory(path) for path in (directory, entry, staged)):
            raise ValueError("manifest spool must not be redirected")
        if entry.is_file():
            with entry.open("rb") as stream:
                clocks = stream.readline(_MANIFEST_CLOCK_LINE_BYTES).split()
                # The high-resolution counter is shared across processes and
                # stays precise on Windows Python 3.12. Wall time guards
                # against reusing a spool entry left by an earlier boot.
                if (len(clocks) == 2 and all(value.isdigit() for value in clocks)
                        and started < int(clocks[0]) <= time.perf_counter_ns()
                        and started_wall <= int(clocks[1])):
                    header = stream.readline(70)
                    for status in ("200", "404"):
                        if header == f"{identity} {status}\n".encode("ascii"):
                            if status == "200":
                                with destination.open("wb") as output:
                                    shutil.copyfileobj(stream, output)
                            return status
        status = fetch(url, destination)
        if status == "200" and destination.stat().st_size > MAX_SHARED_MANIFEST_BYTES:
            return status
        if status in ("200", "404"):
            directory.mkdir(exist_ok=True)
            fd = os.open(staged, os.O_CREAT | os.O_TRUNC | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
            with os.fdopen(fd, "wb") as output:
                output.seek(_MANIFEST_CLOCK_LINE_BYTES)
                output.write(f"{identity} {status}\n".encode("ascii"))
                if status == "200":
                    with destination.open("rb") as stream:
                        shutil.copyfileobj(stream, output)
                output.seek(0)
                published_wall = time.time_ns()
                published = time.perf_counter_ns()
                output.write(f"{published:020d} {published_wall:020d}\n".encode("ascii"))
            staged.replace(entry)
        return status


def restore_ltars(candidate, cache: Path, build: Path):
    """Resolve missing archive descriptors in one pass over Lake's mappings."""
    ltars = {}
    if candidate and candidate.is_file():
        _header, rows, _artifacts = parse_manifest(candidate.read_bytes())
        ltars = {key: archive for key, data in rows.items() if (archive := archive_descriptor(data))}
    lean = build / "lib/lean"
    targets = {}
    for trace in lean.rglob("*.trace"):
        dep_hash = json.loads(trace.read_text()).get("depHash")
        dst = build / "ir" / trace.relative_to(lean).with_suffix(".ltar")
        if isinstance(dep_hash, str) and dep_hash and not dst.exists():
            targets.setdefault(dep_hash, []).append(dst)
    missing = targets.keys() - ltars.keys()
    if not targets or not cache.is_dir():
        return
    if any(redirected_directory(path) for path in (cache, cache / "outputs", cache / "artifacts")):
        raise ValueError("refusing redirected Lake cache storage")
    with cache_activity(cache):
        if missing:
            for mapping in _output_records(cache):
                dep_hash = mapping.stem
                if dep_hash in missing and not redirected_directory(mapping):
                    if ltar := archive_descriptor(output_data(mapping)):
                        ltars[dep_hash] = ltar
                        missing.remove(dep_hash)
                        if not missing:
                            break
        for dep_hash, destinations in targets.items():
            if dep_hash not in ltars:
                continue
            src = cache / "artifacts" / ltars[dep_hash]
            if not src.is_file() or redirected_directory(src):
                continue
            for dst in destinations:
                dst.parent.mkdir(parents=True, exist_ok=True)
                try:
                    os.link(src, dst)
                except FileExistsError:
                    pass
                except OSError:
                    shutil.copy2(src, dst)


def _output_records(cache: Path):
    for namespace in (cache / "outputs").glob("*"):
        if not redirected_directory(namespace) and namespace.is_dir():
            yield from namespace.glob("*.json")


def compile_once(project, env, targets, compile_work):
    """Wait for an equivalent producer, then give Lake its verified local outputs."""
    from contextlib import ExitStack

    from qatlib.env import checkpoint
    from qatlib.env.singleflight import try_key
    from qatlib.env.telemetry import Phase, span

    if not env.get("LAKE_CACHE_DIR") or not (project / "lean-toolchain").is_file():
        return compile_work()
    # A separate lock directory allows builds to acquire object and checkpoint
    # locks without recursively owning a colliding slot.
    root = Path(env["LAKE_CACHE_DIR"]) / ".qatlib-build"
    key = cache_key(checkpoint.local_identity(project), env.get("ELAN_TOOLCHAIN", ""),
                    platform.system(), platform.machine(), *sorted(set(targets)))
    deadline = env.get("QATLIB_STAGE_DEADLINE")
    with ExitStack() as stack:
        try:
            stack.enter_context(try_key(root, key))
        except BlockingIOError:
            with span(Phase.LOCK_WAIT, env=env):
                stack.enter_context(key_lock(root, key, deadline=float(deadline) if deadline else None))
            checkpoint.restore(project, env)
        return compile_work()
