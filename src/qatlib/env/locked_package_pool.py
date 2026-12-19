"""Immutable Lake module seeds with private, atomic build-directory restores."""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
from dataclasses import dataclass
import errno
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
import uuid

from qatlib.env import trash
from qatlib.env.file_lock import locked_until
from qatlib.env.singleflight import run_once, shared_lock
from qatlib.locations import locked_package_pool_path
from qatlib.project.git import git, matches_repository, redirected_directory, repository_identity
from qatlib.project.git_identity import assert_clean_git_sources
from qatlib.project.lake import manifest


SCHEMA = 1
FORMAT = "lake-4.35-module-arts"
TRACE_SCHEMA = "2025-09-10"
LIMIT = 16 * 1024 * 1024
MAX_FILES = 120_000
MAX_ENTRIES = 4096
BLOCK = 1024 * 1024
HEX = re.compile(r"[0-9a-f]{64}\Z")
REV = re.compile(r"[0-9a-f]{40}\Z")
PART = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_'-]*\Z")
DOMAIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")
UNSUPPORTED_CLONE = {errno.ENOSYS, errno.ENOTSUP, errno.EXDEV, errno.ENOTTY, errno.EINVAL}
OUTPUTS = {"i": ("lib/lean", "ilean"), "c": ("ir", "c"), "b": ("ir", "bc"),
           "r": ("lib/lean", "ir"), "rs": ("lib/lean", "ir.sig")}


class Rejected(ValueError):
    """The entry cannot be safely shared."""


ERRORS = (OSError, ValueError, KeyError, TypeError, RecursionError, subprocess.SubprocessError)


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _digest(value):
    return hashlib.sha256(value).hexdigest()


def _time(deadline):
    remaining = 300 if deadline is None else deadline - time.monotonic()
    if remaining <= 0:
        raise subprocess.TimeoutExpired("locked package pool", 0)
    return min(remaining, 300)


def _info(path, *, directory=False, private_file=False):
    info = path.lstat()
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    if (not kind(info.st_mode) or (getattr(info, "st_file_attributes", 0) & 0x400)
            or (private_file and info.st_nlink != 1)):
        raise Rejected("unsafe directory or file")
    return info


def _directories(path, *, base=None):
    for part in (*reversed(path.parents), path):
        if base is None or part.is_relative_to(base):
            _info(part, directory=True)


def _read(path, limit, *, private=False):
    info = _info(path, private_file=private)
    if info.st_size > limit:
        raise Rejected("oversize metadata")
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        if not os.path.samestat(info, os.fstat(stream.fileno())):
            raise Rejected("metadata replaced")
        data = stream.read(limit + 1)
    if len(data) != info.st_size:
        raise Rejected("metadata size changed")
    return data


def _sha_file(path, deadline):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(BLOCK), b""):
            _time(deadline)
            digest.update(block)
    return digest.hexdigest()


def _relative(value):
    if (not isinstance(value, str) or not value or "\\" in value or ":" in value
            or any(part in {"", ".", ".."} for part in value.split("/"))):
        raise Rejected("invalid relative path")
    name = PurePosixPath(value)
    if any(part.endswith((" ", ".")) or any(ord(char) < 32 for char in part)
           or re.fullmatch(r"CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9]", part.split(".")[0], re.I)
           for part in name.parts):
        raise Rejected("nonportable relative path")
    return name


def _sync_dir(path):
    if os.name != "nt":
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def _write_json(path, value):
    data = _json(value)
    if len(data) > LIMIT:
        raise Rejected("pool metadata exceeds size limit")
    with path.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def _recycle(path):
    try:
        return trash.trash(path)
    except (OSError, trash.TrashError) as error:
        return {"original_path": str(path), "error": str(error), "moved_to_trash": False}


def _rename_new(source, target):
    """Install a complete directory without replacing even an empty one."""
    if os.name == "nt":
        source.rename(target)
        return
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        result = libc.renamex_np(os.fsencode(source), os.fsencode(target), 4)  # RENAME_EXCL
    elif sys.platform.startswith("linux") and hasattr(libc, "renameat2"):
        result = libc.renameat2(-100, os.fsencode(source), -100, os.fsencode(target), 1)  # RENAME_NOREPLACE
    else:
        raise OSError(errno.ENOTSUP, "atomic no-replace rename unavailable")
    if result:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


def _clone(source, target):
    if sys.platform == "darwin":
        libc = ctypes.CDLL(None, use_errno=True)
        with source.open("rb") as stream:
            result = libc.fclonefileat(stream.fileno(), -2, os.fsencode(target), 0)  # AT_FDCWD
        if result:
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code))
    elif sys.platform.startswith("linux"):
        import fcntl

        # _IOW(0x94, 9, int). The MIPS and PowerPC ioctl ABI uses WRITE=4.
        special = platform.machine().lower().startswith(("mips", "ppc", "powerpc", "sparc"))
        request = (0x80000000 if special else 0x40000000) | 0x00049409
        with source.open("rb") as src, target.open("xb") as dst:
            fcntl.ioctl(dst.fileno(), request, src.fileno())
    else:
        raise OSError(errno.ENOTSUP, "copy-on-write clone unavailable")


def _copy(source, target, deadline):
    with source.open("rb") as src, target.open("xb") as dst:
        for block in iter(lambda: src.read(BLOCK), b""):
            _time(deadline)
            dst.write(block)


def _probe(source, target, digest, deadline):
    # Exercise an actual copied block, then restore the temporary inode's bytes.
    with target.open("r+b") as stream:
        original = stream.read(1)
        stream.seek(0)
        stream.write(bytes([original[0] ^ 0xff]))
        stream.flush()
        try:
            if _sha_file(source, deadline) != digest:
                raise Rejected("clone write changed seed")
        finally:
            stream.seek(0)
            stream.write(original)


def _transfer(rows, source, target, *, mode, deadline, validate_source, durable=False, traces=None):
    directories = {target}
    probed = False
    for name, size, digest in rows:
        _time(deadline)
        src, dst = source / name, target / name
        source_info = validate_source(src)
        dst.parent.mkdir(parents=True, exist_ok=True)
        if traces and name in traces:
            with dst.open("xb") as stream:
                stream.write(traces[name])
        elif source_info.st_size != size:
            raise Rejected("artifact size differs from manifest")
        elif mode == "reflink":
            _clone(src, dst)
        else:
            _copy(src, dst, deadline)
        if os.path.samestat(source_info, _info(dst, private_file=True)):
            raise Rejected("materialization aliases seed inode")
        dst.chmod(0o600)
        if mode == "reflink" and not probed and not name.endswith(".trace"):
            _probe(src, dst, digest, deadline)
            probed = True
        if _sha_file(dst, deadline) != digest:
            raise Rejected("artifact digest differs from manifest")
        if durable:
            with dst.open("r+b") as stream:
                os.fsync(stream.fileno())
            dst.chmod(0o444)
            directories.update(p for p in dst.parents if p.is_relative_to(target))
    if durable:
        for directory in sorted(directories, key=lambda path: len(path.parts), reverse=True):
            directory.chmod(0o555)
            _sync_dir(directory)


def _copy_budget(path, rows, deadline):
    # Reserve space for rounding and metadata. A quota can still fail the copy.
    count = len(rows)
    needed = sum(size for _, size, _ in rows) + count * 8192
    if _time(deadline) < max(1, needed / (32 * BLOCK)):
        raise Rejected("insufficient deadline for private copy")
    if hasattr(os, "statvfs"):
        fs = os.statvfs(path)
        if fs.f_favail < count * 2 or fs.f_bavail * fs.f_frsize < needed:
            raise OSError(errno.ENOSPC, "insufficient available space for private copy")
    elif shutil.disk_usage(path).free < needed:
        raise OSError(errno.ENOSPC, "insufficient available space for private copy")


def _local_volume(path):
    if sys.platform.startswith("linux"):
        # The nearest mount wins, including a local-looking path on a network mount.
        with open("/proc/self/mountinfo", encoding="utf-8", errors="surrogateescape") as stream:
            mounts = []
            for line in stream:
                if " - " not in line:
                    continue
                left, right = line.split(" - ", 1)
                mount = Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), left.split()[4]))
                if path.is_relative_to(mount):
                    mounts.append((len(mount.parts), right.split()[0]))
        return bool(mounts and max(mounts)[1] in {"xfs", "btrfs", "ext4", "tmpfs", "overlay", "zfs", "bcachefs"})
    if os.name == "nt":
        return ctypes.windll.kernel32.GetDriveTypeW(path.anchor) == 3  # DRIVE_FIXED
    if sys.platform == "darwin":
        # Darwin's POSIX statvfs need not expose MNT_LOCAL. Read the native
        # struct statfs layout from <sys/mount.h>.
        class StatFS(ctypes.Structure):
            _fields_ = [("block_size", ctypes.c_uint32), ("io_size", ctypes.c_int32),
                        ("counts", ctypes.c_uint64 * 5), ("fsid", ctypes.c_int32 * 2),
                        ("owner", ctypes.c_uint32), ("type", ctypes.c_uint32),
                        ("flags", ctypes.c_uint32), ("subtype", ctypes.c_uint32),
                        ("type_name", ctypes.c_char * 16), ("mount", ctypes.c_char * 1024),
                        ("source", ctypes.c_char * 1024), ("reserved", ctypes.c_uint32 * 8)]

        libc = ctypes.CDLL(None, use_errno=True)
        statfs = getattr(libc, "statfs$INODE64", None) or libc.statfs
        info = StatFS()
        if statfs(os.fsencode(path), ctypes.byref(info)):
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code))
        return bool(info.flags & 0x1000) and info.type_name in {b"apfs", b"hfs"}
    return False


@dataclass(frozen=True)
class Settings:
    root: Path
    domain: str
    read_only: bool
    export: bool
    allow_copy: bool

    @classmethod
    def from_env(cls, env):
        root = locked_package_pool_path(env)
        if root is None:
            return None
        domain = env.get("QATLIB_LOCKED_PACKAGE_POOL_TRUST_DOMAIN")
        read_only = env.get("QATLIB_LOCKED_PACKAGE_POOL_READ_ONLY") == "1"
        export = env.get("QATLIB_LOCKED_PACKAGE_POOL_EXPORT") == "1"
        if (read_only or export) and not domain:
            raise Rejected("cross-identity pools require an explicit trust domain")
        domain = domain or ("uid-" + str(os.geteuid()) if os.name != "nt" else "local")
        if not DOMAIN.fullmatch(domain) or (read_only and export):
            raise Rejected("invalid pool trust domain or access mode")
        return cls(root, domain, read_only, export, env.get("QATLIB_LOCKED_PACKAGE_POOL_ALLOW_COPY") == "1")


def _summary(env, project):
    initial = {"enabled": bool(env.get("QATLIB_LOCKED_PACKAGE_POOL")), "mode": "none",
               "read_only_consumer": env.get("QATLIB_LOCKED_PACKAGE_POOL_READ_ONLY") == "1",
               "entries": 0, "usable": False}
    settings = Settings.from_env(env)
    if settings is None:
        return initial
    status = SeedPool(settings).summary(initial)
    if project is not None and status["usable"]:
        path = project / ".lake/qatlib/pool-materialization.json"
        try:
            _directories(path.parent, base=project)
            record = json.loads(_read(path, 4096, private=True))
            if record["scope"] == _scope(settings) and record["mode"] in {"reflink", "copy"}:
                status["mode"] = record["mode"]
        except ERRORS:
            pass
    return status


def summary(env, project=None):
    """Read a fixed number of small metadata records, with no locks or scan."""
    try:
        return _summary(env, project)
    except ERRORS:
        return {"enabled": True, "mode": "none",
                "read_only_consumer": env.get("QATLIB_LOCKED_PACKAGE_POOL_READ_ONLY") == "1",
                "entries": None, "usable": False}


def _scope(settings):
    return _digest(_json([str(settings.root), settings.domain]))


def record_materialization(project, settings, rows):
    """Write the last observed mode only to the consumer's private worktree."""
    modes = {row["materialization_mode"] for row in rows.values() if row["status"] == "pool_seed_hit"}
    if not modes:
        return
    from qatlib.env.workspace import atomic_json

    path = project / ".lake/qatlib/pool-materialization.json"
    try:
        if any(redirected_directory(part) for part in (path.parent.parent, path.parent, path)):
            return
        atomic_json(path, {"scope": _scope(settings), "mode": "copy" if "copy" in modes else "reflink"})
    except OSError:
        # The materialization is already complete and usable. Diagnosis is optional.
        pass


class SeedPool:
    def __init__(self, settings):
        self.settings = settings
        self.root = settings.root
        self.entries = self.root / "entries"
        self.activity = self.root / "activity.lock"
        self.ledger = self.root / "ledger.json"
        self.ledger_lock = self.root / "ledger.lock"

    def _root(self, *, create=False, check_volume=True):
        _directories(self.root.parent)
        if create:
            if self.settings.read_only:
                raise Rejected("read-only pool")
            self.root.mkdir(mode=0o700, exist_ok=True)
        root = _info(self.root, directory=True)
        if check_volume and not _local_volume(self.root):
            raise Rejected("unsupported pool filesystem")
        if os.name != "nt":
            if root.st_mode & 0o022:
                raise Rejected("pool root allows other users to write")
            if self.settings.read_only:
                for parent in self.root.parents:
                    info = _info(parent, directory=True)
                    if (info.st_uid not in {0, root.st_uid}
                            or (info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX)):
                        raise Rejected("publisher directory is replaceable by another identity")
            elif root.st_uid != os.geteuid() or (not self.settings.export and root.st_mode & 0o077):
                raise Rejected("pool root is not private to the current owner")
        return root

    def _owned(self, path, root, *, directory=False, immutable=False):
        info = _info(path, directory=directory, private_file=not directory)
        if info.st_dev != root.st_dev:
            raise Rejected("nested mount inside pool")
        if os.name != "nt":
            if info.st_uid != root.st_uid or info.st_mode & 0o022 or (immutable and info.st_mode & 0o222):
                raise Rejected("unprotected pool metadata or seed")
        return info

    def _policy(self, root, *, create=False, deadline=None):
        path = self.root / "publisher.json"
        expected = {"schema": SCHEMA, "domain": self.settings.domain,
                    "export": self.settings.read_only or self.settings.export}
        if create:
            self._lock_path(self.root / "publisher.lock")
            with locked_until(self.root / "publisher.lock", deadline):
                if not os.path.lexists(path):
                    self._replace_json(path, expected)
        self._owned(path, root)
        if json.loads(_read(path, 4096, private=True)) != expected:
            raise Rejected("pool publisher or trust domain differs")

    def _lock_path(self, path):
        try:
            descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(descriptor)
        self._owned(path, self._root(check_volume=False))

    @contextmanager
    def _activity(self, root, deadline, *, write=False):
        if self.settings.read_only:
            # Published export versions are retained by the publisher. There
            # is no consumer lock, lease, ledger update or writable seed handle.
            yield
            return
        self._lock_path(self.activity)
        with (locked_until if write else shared_lock)(self.activity, deadline=deadline):
            yield

    def _replace_json(self, path, value):
        stage = path.with_name("." + path.name + "-" + uuid.uuid4().hex)
        try:
            _write_json(stage, value)
            stage.chmod(0o644 if self.settings.export else 0o600)
            stage.replace(path)
            _sync_dir(path.parent)
        finally:
            if stage.exists():
                _recycle(stage)

    def _ledger(self, root):
        try:
            self._owned(self.ledger, root)
            data = json.loads(_read(self.ledger, 1024 * 1024, private=True))
        except FileNotFoundError:
            return {"schema": SCHEMA, "mode": "none", "entries": {}}
        if (data["schema"] != SCHEMA or data["mode"] not in {"reflink", "copy", "none"}
                or not isinstance(data["entries"], dict) or len(data["entries"]) > MAX_ENTRIES):
            raise Rejected("invalid pool ledger")
        for key, row in data["entries"].items():
            if (not HEX.fullmatch(key) or type(row["active"]) is not bool
                    or type(row["published"]) not in {int, float} or not math.isfinite(row["published"])):
                raise Rejected("invalid pool ledger row")
        return data

    def summary(self, initial):
        try:
            root = self._root(check_volume=False)
            self._policy(root)
            status = self.root / "status.json"
            self._owned(status, root)
            data = json.loads(_read(status, 4096, private=True))
            if (data["schema"] != SCHEMA or data["mode"] not in {"reflink", "copy", "none"}
                    or type(data["entries"]) is not int or not 0 <= data["entries"] <= MAX_ENTRIES):
                raise Rejected("invalid pool status")
            return {**initial, "mode": data["mode"], "entries": data["entries"],
                    "usable": data["entries"] > 0}
        except FileNotFoundError:
            return initial

    def _save_ledger(self, ledger):
        self._replace_json(self.ledger, ledger)
        self._replace_json(self.root / "status.json", {
            "schema": SCHEMA, "mode": ledger["mode"],
            "entries": sum(row["active"] is True for row in ledger["entries"].values()),
        })

    def _update_ledger(self, root, seed, mode, deadline):
        self._lock_path(self.ledger_lock)
        with locked_until(self.ledger_lock, deadline):
            ledger = self._ledger(root)
            if seed not in ledger["entries"]:
                if len(ledger["entries"]) >= MAX_ENTRIES:
                    raise Rejected("pool entry limit reached")
                ledger["entries"][seed] = {"active": True, "published": time.time()}
            elif ledger["entries"][seed]["active"] is not True:
                raise Rejected("seed is invalidated")
            elif ledger["mode"] == mode:
                return
            ledger["mode"] = mode
            self._save_ledger(ledger)

    def _entry(self, entry, root):
        key = entry.key
        self._owned(self.entries, root, directory=True)
        directory = self.entries / key
        self._owned(directory, root, directory=True, immutable=True)
        self._owned(directory / "build", root, directory=True, immutable=True)
        index = directory / "manifest.json"
        self._owned(index, root, immutable=True)
        data = json.loads(_read(index, LIMIT, private=True))
        if data["key"] != key or _json(data["identity"]) != _json(entry.identity):
            raise Rejected("seed identity differs")
        rows, modules = _rows(data["files"])
        if data["mode"] not in {"reflink", "copy"}:
            raise Rejected("invalid seed mode")
        return directory, rows, modules, data["mode"]

    def materialize(self, entry, *, deadline=None, verify=None):
        stage = None
        installed = False
        target = entry.package / ".lake/build"
        try:
            if os.path.lexists(target):
                return {"status": "fallback", "reason": "existing_build", "materialization_mode": "none"}
            root = self._root()
            self._policy(root)
            _directories(entry.package)
            with self._activity(root, deadline):
                if not self.settings.read_only:
                    ledger = self._ledger(root)
                    if ledger["entries"].get(entry.key, {}).get("active") is not True:
                        raise FileNotFoundError("seed is absent or inactive")
                directory, rows, modules, _mode = self._entry(entry, root)
                artifacts = directory / "build"
                parent = target.parent
                parent.mkdir(exist_ok=True)
                _info(parent, directory=True)
                if not _local_volume(parent):
                    raise Rejected("unsupported destination filesystem")

                def source_info(path):
                    for part in path.parents:
                        if not part.is_relative_to(artifacts):
                            break
                        self._owned(part, root, directory=True, immutable=True)
                    return self._owned(path, root, immutable=True)

                mode, stage = self._stage(rows, artifacts, parent, deadline, source_info)
                _time(deadline)
                _rename_new(stage, target)
                installed = True
            # Lake may consult private build metadata. It never opens the seed.
            if verify is not None:
                verify(entry, modules)
            return {"status": "pool_seed_hit", "seed": entry.key, "materialization_mode": mode}
        except ERRORS as error:
            receipt = self._failure(error)
            if installed:
                from qatlib.env.admission import CacheError

                quarantine = target.with_name(".qatlib-rejected-" + uuid.uuid4().hex)
                try:
                    _rename_new(target, quarantine)
                except OSError as rollback:
                    raise CacheError("could not quarantine the rejected package build") from rollback
                receipt["trash"] = _recycle(quarantine)
            elif stage is not None and stage.exists():
                receipt["trash"] = _recycle(stage)
            return receipt

    @staticmethod
    def _failure(error):
        reason = {"FileNotFoundError": "missing_seed", "PermissionError": "permission",
                  "TimeoutExpired": "deadline", "FileExistsError": "existing_build"}.get(type(error).__name__)
        if isinstance(error, OSError):
            if error.errno in {errno.ENOSPC, getattr(errno, "EDQUOT", -1)}:
                reason = "capacity"
            elif error.errno in UNSUPPORTED_CLONE:
                reason = "reflink_unavailable"
        receipt = {"status": "fallback", "reason": reason or "validation", "materialization_mode": "none"}
        if isinstance(error, Rejected):
            receipt["detail"] = str(error)
        if getattr(error, "pool_trash", None) is not None:
            receipt["trash"] = error.pool_trash
        return receipt

    def _stage(self, rows, source, parent, deadline, source_info, *, durable=False, traces=None):
        # Windows and cross-volume destinations have no CoW implementation.
        mode = "reflink" if os.name != "nt" and source.stat().st_dev == parent.stat().st_dev else "copy"
        if mode == "copy" and not self.settings.allow_copy:
            raise OSError(errno.EXDEV, "private copy is disabled")
        while True:
            if mode == "copy":
                _copy_budget(parent, rows, deadline)
            stage = Path(tempfile.mkdtemp(prefix=".qatlib-seed-", dir=parent))
            try:
                _transfer(rows, source, stage, mode=mode, deadline=deadline,
                          validate_source=source_info, durable=durable, traces=traces)
                return mode, stage
            except ERRORS as error:
                receipt = _recycle(stage)
                # Only a volume capability failure may start a fresh copy.
                if (mode == "reflink" and self.settings.allow_copy and isinstance(error, OSError)
                        and error.errno in UNSUPPORTED_CLONE and not stage.exists()):
                    mode = "copy"
                    continue
                error.pool_trash = receipt
                raise

    def publish(self, entry, *, deadline=None, verify):
        """Export validated module facets from an already-built private package."""
        try:
            root = self._root(create=True)
            self._policy(root, create=True, deadline=deadline)
            self.entries.mkdir(mode=0o755 if self.settings.export else 0o700, exist_ok=True)
            self._owned(self.entries, root, directory=True)
            locks = self.root / ".qatlib-locks"
            locks.mkdir(mode=0o700, exist_ok=True)
            self._owned(locks, root, directory=True)
            with self._activity(root, deadline):
                def reusable():
                    try:
                        _directory, _files, _modules, mode = self._entry(entry, root)
                    except FileNotFoundError:
                        return None
                    self._update_ledger(root, entry.key, mode, deadline)
                    return {"status": "published-existing", "seed": entry.key}

                def produce():
                    source = entry.package / ".lake/build"
                    rows, modules, _traces = _inventory(source, deadline)
                    verify(entry, modules)
                    verified, _modules, traces = _inventory(source, deadline, verified=True)
                    if verified != rows:
                        raise Rejected("outputs changed during native validation")
                    return self._publish(entry, source, rows, traces, root, deadline)

                return run_once(self.root, entry.key, reusable=reusable, produce=produce, deadline=deadline)
        except ERRORS as error:
            return self._failure(error)

    def _publish(self, entry, source, rows, traces, root, deadline):
        stage = Path(tempfile.mkdtemp(prefix=".qatlib-publish-", dir=self.entries))
        try:
            def source_info(path):
                _directories(path.parent, base=source)
                return _info(path)

            mode, build = self._stage(rows, source, stage, deadline, source_info, durable=True, traces=traces)
            _rename_new(build, stage / "build")
            index = stage / "manifest.json"
            _write_json(index, {"key": entry.key, "identity": entry.identity, "files": rows, "mode": mode})
            index.chmod(0o444)
            stage.chmod(0o555)
            _sync_dir(stage)
            _time(deadline)
            # The ledger lock is only held for the final rename and count update.
            self._lock_path(self.ledger_lock)
            with locked_until(self.ledger_lock, deadline):
                ledger = self._ledger(root)
                if len(ledger["entries"]) >= MAX_ENTRIES:
                    raise Rejected("pool entry limit reached")
                _rename_new(stage, self.entries / entry.key)
                _sync_dir(self.entries)
                ledger["entries"][entry.key] = {"active": True, "published": time.time()}
                ledger["mode"] = mode
                self._save_ledger(ledger)
            return {"status": "published", "seed": entry.key, "materialization_mode": mode}
        except ERRORS as error:
            if stage.exists():
                error.pool_trash = _recycle(stage)
            raise

    def gc(self, *, age=86400, limit=16, deadline=None):
        """Invalidate and recycle at most `limit` entries under the activity lock."""
        if self.settings.export or self.settings.read_only:
            raise Rejected("exported pool versions must be retained until all consumers are drained")
        if not 0 <= age or type(limit) is not int or not 0 < limit <= MAX_ENTRIES:
            raise ValueError("invalid pool GC bounds")
        root = self._root()
        self._policy(root)
        self._owned(self.entries, root, directory=True)
        receipts = []
        with self._activity(root, deadline, write=True):
            ledger = self._ledger(root)
            cutoff = time.time() - age
            for key, row in ledger["entries"].copy().items():
                _time(deadline)
                if len(receipts) >= limit:
                    break
                if not HEX.fullmatch(key) or (row["active"] and row["published"] > cutoff):
                    continue
                row["active"] = False
                self._save_ledger(ledger)
                path = self.entries / key
                try:
                    self._owned(path, root, directory=True, immutable=True)
                except FileNotFoundError:
                    receipt = {"original_path": str(path), "already_absent": True}
                else:
                    receipt = _recycle(path)
                    if not receipt.get("error"):
                        _sync_dir(self.entries)
                if not receipt.get("error"):
                    del ledger["entries"][key]
                    self._save_ledger(ledger)
                receipts.append({"seed": key, **receipt})
            if len(receipts) < limit:
                # A dead producer may leave staging or die between rename and
                # ledger commit. The activity lock excludes every live producer.
                from itertools import islice

                with os.scandir(self.entries) as paths:
                    for item in islice(paths, MAX_ENTRIES + limit):
                        _time(deadline)
                        if len(receipts) >= limit:
                            break
                        key = item.name
                        if not (re.fullmatch(r"\.qatlib-publish-[a-z0-9_]+", key)
                                or (HEX.fullmatch(key) and key not in ledger["entries"])):
                            continue
                        path = self.entries / key
                        info = self._owned(path, root, directory=True)
                        if info.st_mtime <= cutoff:
                            receipts.append({"orphan": key, **_recycle(path)})
                _sync_dir(self.entries)
        return receipts


def _artifact(name):
    path = _relative(name)
    if path.parts[:2] == ("lib", "lean") and len(path.parts) >= 3:
        prefix, tail = "lib/lean", path.parts[2:]
        suffixes = ("olean.server", "olean.private", "ir.sig", "olean", "ilean", "trace", "ir")
    elif path.parts[0] == "ir" and len(path.parts) >= 2:
        prefix, tail = "ir", path.parts[1:]
        suffixes = ("c", "bc")
    else:
        raise Rejected("artifact outside module output directories")
    for suffix in suffixes:
        ending = "." + suffix
        if tail[-1].endswith(ending):
            parts = (*tail[:-1], tail[-1].removesuffix(ending))
            if all(PART.fullmatch(part) for part in parts):
                return ".".join(parts), prefix, suffix
    raise Rejected("not a portable module artifact path")


def _rows(items):
    if not isinstance(items, list) or not 0 < len(items) <= MAX_FILES:
        raise Rejected("invalid artifact inventory size")
    groups, canonical = {}, set()
    for row in items:
        name, size, digest = row
        if (type(size) is not int or not 0 < size or not HEX.fullmatch(digest)
                or name.casefold() in canonical):
            raise Rejected("invalid or duplicate artifact")
        module, _prefix, suffix = _artifact(name)
        canonical.add(name.casefold())
        groups.setdefault(module, set()).add(suffix)
    required = {"trace", "olean", "ilean", "c"}
    extra = {"olean.server", "olean.private", "ir.sig", "ir"}
    for facets in groups.values():
        if not required <= facets or (facets & extra and not extra <= facets):
            raise Rejected("incomplete module artifact group")
    return items, list(groups)


def _files(directory, device, deadline):
    _time(deadline)
    if _info(directory, directory=True).st_dev != device:
        raise Rejected("nested mount in build output")
    with os.scandir(directory) as entries:
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                yield from _files(Path(entry.path), device, deadline)
            else:
                yield Path(entry.path)


def _module_trace(path):
    data = json.loads(_read(path, LIMIT))
    if data.get("schemaVersion") != TRACE_SCHEMA or not re.fullmatch(r"[0-9a-f]{16}", data["depHash"]):
        raise Rejected("unknown Lake trace format")
    # Inputs and diagnostic logs may contain producer paths. Only carry
    # the depHash; Lake recomputes it and all private artifact hashes.
    return data, _json({"schemaVersion": TRACE_SCHEMA, "depHash": data["depHash"]})


def _inventory(build, deadline, *, verified=False):
    from qatlib.env.artifact_state import artifact_name

    _directories(build)
    device = build.stat().st_dev
    groups, traces = {}, {}
    for subdir in ("lib/lean", "ir"):
        directory = build / subdir
        _directories(directory, base=build)
        for path in _files(directory, device, deadline):
            _time(deadline)
            _info(path)
            name = path.relative_to(build).as_posix()
            if name.endswith((".setup.json", ".hash", ".ltar", ".o", ".o.export", ".dynlib")):
                continue
            module, _prefix, suffix = _artifact(name)
            groups.setdefault(module, {})[suffix] = name
            if len(groups) > MAX_FILES // 4:
                raise Rejected("too many modules")

    rows = []
    for facets in groups.values():
        trace_name = facets["trace"]
        trace, portable = _module_trace(build / trace_name)
        traces[trace_name] = portable
        outputs = trace.get("outputs")
        if verified and outputs is not None:
            if not isinstance(outputs, dict) or set(outputs) - {"m", "o", *OUTPUTS}:
                raise Rejected("trace refers to an unsupported artifact")
            oleans = outputs["o"]
            if not isinstance(oleans, list) or len(oleans) not in {1, 3}:
                raise Rejected("invalid OLean group")
            described = dict(zip(("olean", "olean.server", "olean.private"), oleans))
            described.update((suffix, outputs[key]) for key, (_, suffix) in OUTPUTS.items() if key in outputs)
            if described.keys() != facets.keys() - {"trace"}:
                raise Rejected("Lake output descriptors do not cover the module group")
            for suffix, descriptor in described.items():
                sidecar = build / (facets[suffix] + ".hash")
                if _read(sidecar, 16).decode() + "." + suffix != artifact_name(descriptor):
                    raise Rejected("artifact disagrees with native Lake output digest")
        for name in facets.values():
            path = build / name
            info = _info(path)
            if name == trace_name:
                rows.append([name, len(portable), _digest(portable)])
            else:
                rows.append([name, info.st_size, _sha_file(path, deadline)])
    rows, modules = _rows(sorted(rows))
    return rows, modules, traces


@dataclass(frozen=True)
class Seed:
    package: Path
    identity: dict

    @property
    def key(self):
        return _digest(_json(self.identity))


def _portable_config(raw):
    data = tomllib.loads(raw.decode("utf-8"))
    disallowed = {"extern_lib", "input_file", "input_dir", "plugins", "dynlibs",
                  "precompileModules", "precompileImports", "precompileLibrary", "extraDepTargets",
                  "moreLinkArgs", "weakLinkArgs", "moreLeancArgs", "weakLeancArgs"}
    for section in (data, *data.get("lean_lib", []), *data.get("lean_exe", [])):
        if any(section.get(field) for field in disallowed):
            raise Rejected("native, plugin, or generated inputs")
        if section.get("buildDir", ".lake/build") != ".lake/build":
            raise Rejected("nonstandard build layout")
        if any(not re.fullmatch(r"-D[A-Za-z0-9_.]+=[A-Za-z0-9_.+-]+", arg)
               for field in ("moreLeanArgs", "weakLeanArgs", "leanArgs")
               for arg in section.get(field, [])):
            raise Rejected("unverified Lean argument")
        for field, default in (("lakeDir", ".lake"), ("leanLibDir", "lib/lean"), ("irDir", "ir")):
            if section.get(field, default) != default:
                raise Rejected("nonstandard artifact layout")
        if section.get("srcDir", ".") != ".":
            _relative(section["srcDir"])
    return data


def _pin(entry, base):
    if entry.get("type") != "git" or not REV.fullmatch(entry.get("rev", "")):
        raise Rejected("dependency is not an exact Git pin")
    identity = repository_identity(entry["url"], base)
    if identity is None:
        raise Rejected("unknown dependency source")
    subdir = entry.get("subDir") or ""
    if subdir:
        _relative(subdir)
    return {"source": [str(part) if isinstance(part, Path) else part for part in identity],
            "name": entry["name"].strip("«»"), "scope": entry.get("scope", ""),
            "revision": entry["rev"], "subDir": subdir,
            "config_file": entry.get("configFile", "lakefile.toml"),
            "manifest_file": entry.get("manifestFile", "lake-manifest.json")}


class WorktreePool:
    """Connect the pool to Lake's checked-out sources and native verification."""

    def __init__(self, settings, project, env, options, deadline, installed=None):
        if settings.root.is_relative_to(project) or project.is_relative_to(settings.root):
            raise Rejected("pool and worktree overlap")
        self.store = SeedPool(settings)
        self.project, self.env, self.deadline = project, env, deadline
        self.options = list(options)
        if any(not re.fullmatch(r"-K[A-Za-z0-9_.]+(?:=[A-Za-z0-9_.+-]+)?", opt) for opt in self.options):
            raise Rejected("unverified Lake options")
        path = project / ".lake/package-overrides.json"
        if os.path.lexists(path):
            raise Rejected("Lake package overrides are active")
        if any(env.get(name) for name in ("LEAN_PATH", "LEAN_SRC_PATH", "LEAN_OPTS", "LEAN_ABORT_ON_PANIC",
                                          "LEAN_GITHASH", "LAKE_LEAN", "LAKE_HOME")):
            raise Rejected("external Lean inputs")
        self.lock = {row["name"].strip("«»"): row for row in manifest(project)["packages"]}
        self.pins = {}
        self.installed = installed
        self.build_inputs = None

    def _toolchain(self):
        from qatlib.env.toolchain import resolve_installed_toolchain

        installed = self.installed or resolve_installed_toolchain(self.project, self.env)
        self.installed = installed
        lean, lake = (subprocess.check_output([str(path), "--version"], cwd=self.project, env=self.env,
                                             text=True, stderr=subprocess.PIPE, timeout=_time(self.deadline)).strip()
                      for path in (installed.lean, installed.lake))
        version = re.search(r"version 4\.35\.\d+(?:-[\w.-]+)?, ([^,]+), commit ([0-9a-f]{40})", lean)
        lake_commit = re.search(r"src\+([0-9a-f]{7,40})\b", lake)
        if not version or not lake_commit or not version[2].startswith(lake_commit[1]):
            raise Rejected("unsupported Lean/Lake build")
        if ("version " + installed.lock.split(":v", 1)[1] + ",") not in lean:
            raise Rejected("installed Lean build differs from the project toolchain")
        return {"toolchain": {"lock": installed.lock, "lean": lean, "lake": lake, "commit": version[2]},
                "platform": {"os": sys.platform, "arch": platform.machine(), "abi": version[1],
                             "libc": platform.libc_ver()},
                "flags": {"lake": self.options,
                          "lean": {key: self.env[key] for key in ("LEAN_NUM_THREADS",) if key in self.env}}}

    def _package(self, name, chain):
        if name in self.pins:
            return self.pins[name]
        if name in chain:
            raise Rejected("cyclic dependency closure")
        entry = self.lock[name]
        pin = _pin(entry, self.project)
        # Lake's translate-config drops executable declarations; its result
        # cannot establish that a Lean DSL configuration is portable.
        if pin["config_file"] != "lakefile.toml":
            raise Rejected("non-declarative Lake configuration")
        root = self.project / ".lake/packages" / name
        package = root / pin["subDir"]
        _directories(package)
        _info(root / ".git", directory=True)
        if not matches_repository(root, self.project, entry, env=self.env, deadline=self.deadline):
            raise Rejected("Git checkout source differs from the lock")
        assert_clean_git_sources(root, expected_head=pin["revision"], reject_untracked=True,
                                 ignored_paths=(".",), derived_prefixes=(b".lake/",), deadline=self.deadline)
        tree = git(root, "ls-tree", "-rz", "--full-tree", pin["revision"], env=self.env, deadline=self.deadline)
        tree.check_returncode()
        directories = {root}
        for index, row in enumerate(tree.stdout.split(b"\0")):
            if index % 256 == 0:
                _time(self.deadline)
            if not row:
                continue
            header, path = row.split(b"\t", 1)
            mode = header.split(b" ", 1)[0]
            relpath = _relative(os.fsdecode(path))
            if mode not in {b"100644", b"100755"} or relpath.parts[0] in {".lake", ".git"}:
                raise Rejected("tracked symlink, submodule, or working state")
            file = root / relpath
            unchecked = [part for part in file.parents if part.is_relative_to(root) and part not in directories]
            for directory in reversed(unchecked):
                _info(directory, directory=True)
                directories.add(directory)
            _info(file)
        if os.path.lexists(package / "lakefile.lean"):
            raise Rejected("non-declarative Lake configuration")
        config = _portable_config(_read(package / "lakefile.toml", LIMIT))
        if pin["manifest_file"] != "lake-manifest.json":
            raise Rejected("nonstandard dependency manifest")
        requirements = {row["name"].strip("«»"): row for row in config.get("require", [])}
        if any("path" in row for row in requirements.values()):
            raise Rejected("path requirement")
        lock_path = package / "lake-manifest.json"
        packages = manifest(package, contents=_read(lock_path, LIMIT))["packages"] if lock_path.exists() else []
        locked = {row["name"].strip("«»"): _pin(row, package) for row in packages}
        if not requirements.keys() <= locked.keys():
            raise Rejected("unlocked transitive dependency")
        for dep, expected in locked.items():
            if _pin(self.lock[dep], self.project) != expected:
                raise Rejected("transitive dependency lock differs")
            self._package(dep, (*chain, name))
        closure = _digest(_json({dep: self.pins[dep][1] for dep in sorted(locked)}))
        result = package, {**pin, "configuration": _digest(_json(config)), "dependencies": closure}
        self.pins[name] = result
        return result

    def seed(self, name):
        package, identity = self._package(name, ())
        if self.build_inputs is None:
            self.build_inputs = self._toolchain()
        return Seed(package, {"schema_version": SCHEMA, "format": FORMAT,
                              "trust_domain": self.store.settings.domain, **identity, **self.build_inputs})

    def verify(self, entry, modules):
        from qatlib.project.git import read_environment

        # A private empty cache prevents a native mapping from hiding a bad seed.
        parent = self.project / ".lake"
        stage = Path(tempfile.mkdtemp(prefix=".qatlib-pool-verify-", dir=parent))
        try:
            env = {key: value for key, value in read_environment(self.env).items()
                   if not (key.startswith("LAKE_") and "CACHE" in key)}
            env.update(LAKE_CACHE_DIR=str(stage / "cache"), LAKE_ARTIFACT_CACHE="false",
                       MATHLIB_NO_CACHE_ON_UPDATE="1")
            targets = [f"@{entry.identity['name']}/+{module}:olean" for module in modules]
            # Windows has a 32K command-line ceiling. Query each bounded batch
            # with Lake's ordinary target parser, including on Unix.
            for offset in range(0, len(targets), 64):
                result = subprocess.run([str(self.installed.lake), "--no-build", "--no-cache", "--rehash",
                                         *self.options, "query", *targets[offset:offset + 64]],
                                        cwd=self.project, env=env, capture_output=True, timeout=_time(self.deadline))
                if result.returncode:
                    raise Rejected("Lake could not verify the module artifacts without a build")
        finally:
            _recycle(stage)
