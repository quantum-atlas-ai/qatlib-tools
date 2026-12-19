"""Bounded retention in the Runner UID's coordinated cache roots."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from collections import Counter
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time
from uuid import uuid4

from qatlib.env import checkpoint, runner_ops, trash
from qatlib.env.runner_ops import RunnerError

ACTIVITY_ENV = "QATLIB_RUNNER_ACTIVITY_LOCK"
TMP_ENV = "QATLIB_RUNNER_TMP"
JOB_NAME = re.compile(r"job-[0-9a-f]{32}")
DOC_DEPENDENCY = re.compile(r"(?:deps|dependency)-[0-9a-f]{64}\.json")
DOC_FILE = re.compile(r"[0-9a-f]{64}\.json")
DOC_STAGING = re.compile(r"\.(source-index|index)-[a-z0-9_]{8}")
GIB = 1024**3


class Deferred(RunnerError):
    def __init__(self, reason):
        super().__init__(reason, 75)


def _safe_info(info, uid, *, regular=False):
    kind = stat.S_ISREG if regular else stat.S_ISDIR
    return (kind(info.st_mode) and not runner_ops.redirected(info) and info.st_uid == uid
            and not info.st_mode & 0o022 and (not regular or info.st_nlink == 1))


@contextmanager
def _lock(path, uid, *, shared=False, create=False, wait=0, parent=None):
    import fcntl

    def acquire(fd):
        flags = (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB
        until = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(fd, flags)
                return
            except BlockingIOError:
                remaining = until - time.monotonic()
                if remaining <= 0:
                    raise Deferred("active_job" if shared else "maintenance_busy") from None
                time.sleep(min(0.05, remaining))

    if parent is None:
        with runner_ops.directory(path.parent) as directory:
            with _lock(path, uid, shared=shared, create=create, wait=wait, parent=directory):
                yield
        return
    if not _safe_info(os.fstat(parent), uid):
        raise RunnerError("invalid_path")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    if create:
        flags |= os.O_CREAT
    try:
        fd = os.open(path.name, flags, 0o600, dir_fd=parent)
    except FileNotFoundError:
        if create:
            raise
        yield
        return
    try:
        if not _safe_info(os.fstat(fd), uid, regular=True):
            raise RunnerError("invalid_path")
        acquire(fd)
        yield
    finally:
        os.close(fd)


@contextmanager
def job_scope(env, *, create_temp=False):
    """Hold the activity lock around a managed job or phase and its descendants."""
    activity = env.get(ACTIVITY_ENV)
    if not activity:
        yield env
        return
    if not sys.platform.startswith("linux"):
        raise RunnerError("unsupported_platform", 1)
    uid = os.geteuid()
    with ExitStack() as stack:
        try:
            stack.enter_context(_lock(runner_ops.absolute(activity), uid, shared=True, create=True))
        except OSError:
            raise RunnerError("invalid_path", 1) from None
        tmp = env.get(TMP_ENV)
        if not tmp or not create_temp:
            yield env
            return
        root = runner_ops.absolute(tmp)
        with runner_ops.directory(root) as parent:
            if not _safe_info(os.fstat(parent), uid):
                raise RunnerError("invalid_path")
            name = "job-" + uuid4().hex
            os.mkdir(name, 0o700, dir_fd=parent)
        job = root / name
        with _lock(job / ".active.lock", uid, create=True):
            try:
                yield {**env, "RUNNER_TEMP": str(job), "TMPDIR": str(job), "TMP": str(job), "TEMP": str(job)}
            finally:
                with runner_ops.directory(job) as parent:
                    fd = os.open(".completed", os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                                 0o600, dir_fd=parent)
                    os.close(fd)


class Scan:
    def __init__(self, limit, deadline, uid, device, mounts=()):
        self.left = limit
        self.deadline = deadline
        self.uid = uid
        self.device = device
        self.mounts = mounts

    def check(self):
        if time.monotonic() >= self.deadline:
            raise RunnerError("timeout", 124)

    def count(self):
        self.check()
        if self.left <= 0:
            raise RunnerError("scan_limit", 1)
        self.left -= 1

    def entries(self, path, *, volatile=False):
        self.check()
        with os.scandir(path) as entries:
            for item in entries:
                self.count()
                if item.path in self.mounts:
                    raise RunnerError("invalid_path")
                try:
                    info = item.stat(follow_symlinks=False)
                except FileNotFoundError:
                    if not volatile:
                        raise
                    continue
                yield Path(item.path), info

    def directory_ok(self, info):
        return _safe_info(info, self.uid) and info.st_dev == self.device

    def file_ok(self, info):
        return _safe_info(info, self.uid, regular=True) and info.st_dev == self.device

    def tree(self, path, info):
        """Measure one tree without following links, mounts or multiply linked files."""
        pending = [(path, info)]
        size = allocated = 0
        while pending:
            item, entry = pending.pop()
            allocated += _allocated(entry)
            if self.directory_ok(entry):
                pending.extend(self.entries(item))
            elif self.file_ok(entry):
                size += entry.st_size
            else:
                return None
        return size, allocated


@dataclass(frozen=True)
class Entry:
    path: Path
    modified: float
    logical: int
    allocated: int


def _allocated(info):
    return info.st_blocks * 512 if hasattr(info, "st_blocks") else info.st_size


def _file(path, info):
    return Entry(path, info.st_mtime, info.st_size, _allocated(info))


def _doc_entries(root, scan):
    from qatlib.lean.doc_references import SOURCE_CACHE_NAME

    groups = {"source": [], "dependency": [], "files": [], "staging": []}

    def orphan(path, info, patterns):
        if not scan.directory_ok(info) or not DOC_STAGING.fullmatch(path.name):
            return None
        children = list(scan.entries(path))
        if len(children) <= 1 and all(any(pattern.fullmatch(child.name) for pattern in patterns)
                                      and scan.file_ok(item) for child, item in children):
            return Entry(path, info.st_mtime, sum(item.st_size for _, item in children),
                         _allocated(info) + sum(_allocated(item) for _, item in children))
        return None

    unknown = False
    for path, info in scan.entries(root):
        if path.name == ".source.lock":
            continue
        if scan.file_ok(info):
            if SOURCE_CACHE_NAME.fullmatch(path.name):
                groups["source"].append(_file(path, info))
                continue
            if DOC_DEPENDENCY.fullmatch(path.name):
                groups["dependency"].append(_file(path, info))
                continue
        if scan.directory_ok(info):
            if path.name == "files":
                for child, item in scan.entries(path):
                    if DOC_FILE.fullmatch(child.name) and scan.file_ok(item):
                        groups["files"].append(_file(child, item))
                    elif entry := orphan(child, item, (DOC_FILE,)):
                        groups["staging"].append(entry)
                    else:
                        unknown = True
                continue
            if entry := orphan(path, info, (SOURCE_CACHE_NAME, DOC_DEPENDENCY)):
                groups["staging"].append(entry)
                continue
        unknown = True
    return groups, unknown


def _checkpoints(root, scan):
    entries = []
    unknown = False
    for path, info in scan.entries(root):
        if checkpoint.published_archive(path.name) and scan.file_ok(info):
            entries.append(_file(path, info))
        elif path.name != ".fetch.lock" and path.name != ".qatlib-locks":
            unknown = True
    return entries, unknown


def _runner_processes(scan):
    for proc, info in scan.entries(Path("/proc"), volatile=True):
        if proc.name.isdecimal() and info.st_uid == scan.uid and int(proc.name) != os.getpid():
            yield proc


def _process_check(scan):
    """Check same-UID Lean workers and return the visible live process roots."""
    live = []
    for proc in _runner_processes(scan):
        try:
            status = (proc / "status").read_text().splitlines()
            name = next((line.split()[1] for line in status if line.startswith("Name:")), "")
            zombie = any(line.startswith("State:\tZ") for line in status)
            if not zombie and name in {"lake", "lean", "leanir"}:
                raise Deferred("active_process")
            if not zombie:
                live.append(proc)
        except (ProcessLookupError, FileNotFoundError):
            continue
        except PermissionError:
            raise Deferred("coordination_required") from None
    return live


def _occupied_jobs(scan, tmp_root, processes):
    occupied = set()
    for proc in processes:
        try:
            refs = [proc / "cwd", proc / "root"]
            refs.extend(path for path, _ in scan.entries(proc / "fd", volatile=True))
            for ref in refs:
                try:
                    target = Path(os.readlink(ref))
                except FileNotFoundError:
                    continue
                if target.is_relative_to(tmp_root) and target != tmp_root:
                    occupied.add(target.relative_to(tmp_root).parts[0].removesuffix(" (deleted)"))
        except (ProcessLookupError, FileNotFoundError):
            continue
        except PermissionError:
            return None
    return occupied


def _job_entries(root, scan):
    entries = []
    unknown = False
    for path, info in scan.entries(root):
        if JOB_NAME.fullmatch(path.name) and scan.directory_ok(info):
            try:
                marker = (path / ".completed").lstat()
                lock = (path / ".active.lock").lstat()
            except FileNotFoundError:
                unknown = True
                continue
            if scan.file_ok(marker) and marker.st_size == 0 and scan.file_ok(lock):
                sizes = scan.tree(path, info)
                if sizes is not None:
                    entries.append(Entry(path, marker.st_mtime, *sizes))
                    continue
        unknown = True
    return entries, unknown


def _to_trim(entries, *, max_age_s, max_entries, max_bytes, min_age_s=0):
    count, total = len(entries), sum(item.logical for item in entries)
    selected = []
    now = time.time()
    for item in sorted(entries, key=lambda entry: (entry.modified, entry.path)):
        age = now - item.modified
        if age < min_age_s or (age < max_age_s and count <= max_entries and total <= max_bytes):
            break
        count -= 1
        total -= item.logical
        selected.append(item)
    return selected, count > max_entries or total > max_bytes


def _result(state="skipped", entries=None, logical=None, allocated=None, moved=0):
    return {"state": state, "entries": entries, "logical_bytes": logical, "allocated_bytes_estimate": allocated,
            "selected_entries": 0, "selected_logical_bytes": 0, "trash_moved_bytes_estimate": moved}


class Retention:
    def __init__(self, scan, settings, *, apply, processes):
        self.scan = scan
        self.apply = apply
        self.processes = processes
        self.moves_left = settings["move_limit"]
        self.policy = settings["storage_policy"]
        self.results = {name: _result() for name in runner_ops.CATEGORIES}

    def record(self, kind, entries, *, unknown):
        result = _result("incomplete" if unknown else "complete", len(entries),
                         sum(entry.logical for entry in entries), sum(entry.allocated for entry in entries))
        self.results[kind] = result
        return result

    def move(self, item, result):
        self.scan.check()
        if not self.moves_left:
            result["state"] = "incomplete"
            return False
        result["selected_entries"] += 1
        result["selected_logical_bytes"] += item.logical
        if self.apply:
            try:
                trash.trash(item.path)
            except (trash.TrashError, OSError):
                result["state"] = "failed"
                raise RunnerError("trash_failed", 1) from None
            result["trash_moved_bytes_estimate"] += item.allocated
        self.moves_left -= 1
        return True

    def retain(self, kind, entries, selected, *, unknown, occupied=()):
        result = self.record(kind, entries, unknown=unknown)
        result["state"] = "incomplete" if unknown else "complete" if self.apply else "planned"
        for item in selected:
            if kind == "tmp":
                if occupied is None or item.path.name in occupied:
                    result["state"] = "incomplete"
                    continue
                try:
                    with _lock(item.path / ".active.lock", self.scan.uid):
                        if not self.move(item, result):
                            break
                except Deferred:
                    result["state"] = "incomplete"
            elif not self.move(item, result):
                break

    def doc_index(self, root):
        groups, unknown = _doc_entries(root, self.scan)
        all_entries = sum(groups.values(), [])
        caps = {"max_age_s": 30 * 86400, "max_entries": 40000, "max_bytes": 2 * GIB}
        caps.update(self.policy.get("doc_index", {}))
        selected = set()
        for group, maximum in (("source", 32), ("dependency", 256), ("staging", 64)):
            age = min(caps["max_age_s"], 86400) if group == "staging" else caps["max_age_s"]
            excess, _ = _to_trim(groups[group], max_age_s=age, max_entries=maximum, max_bytes=caps["max_bytes"])
            selected.update(excess)
        extra, over = _to_trim([entry for entry in all_entries if entry not in selected], **caps)
        self.retain("doc_index", all_entries, sorted(selected, key=lambda entry: entry.modified) + extra,
                    unknown=unknown or over)

    def checkpoints(self, root):
        entries, unknown = _checkpoints(root, self.scan)
        caps = {"max_age_s": checkpoint.MAX_AGE, "max_entries": 4096, "max_bytes": checkpoint.MAX_BYTES}
        caps.update(self.policy.get("checkpoints", {}))
        selected, over = _to_trim(entries, **caps)
        self.retain("checkpoints", entries, selected, unknown=unknown or over)

    def tmp(self, root):
        entries, unknown = _job_entries(root, self.scan)
        caps = {"max_age_s": 7 * 86400, "min_age_s": 86400, "max_entries": 256, "max_bytes": 16 * GIB}
        caps.update(self.policy.get("tmp", {}))
        selected, over = _to_trim(entries, **caps)
        occupied = _occupied_jobs(self.scan, root, self.processes) if self.apply and selected else set()
        self.retain("tmp", entries, selected, unknown=unknown or over, occupied=occupied)

    def lake_cache(self, root):
        from qatlib.env.workspace import ARTIFACT, gc_map_artifacts

        scan = self.scan
        artifacts = {}
        maps = {}
        unknown = False
        for child in ("artifacts", "outputs"):
            directory = root / child
            if not _managed_directory(directory, scan):
                continue
            for path, info in scan.entries(directory):
                if child == "artifacts":
                    if ARTIFACT.fullmatch(path.name) and stat.S_ISREG(info.st_mode) and not runner_ops.redirected(info):
                        artifacts[path.name] = (info, _file(path, info))
                    else:
                        unknown = True
                elif scan.directory_ok(info):
                    for output, output_info in scan.entries(path):
                        if output.suffix == ".json" and scan.file_ok(output_info):
                            maps[_file(output, output_info)] = None
                        else:
                            unknown = True
                else:
                    unknown = True
        entries = list(maps) + [entry for _, entry in artifacts.values()]
        result = self.record("lake_cache", entries, unknown=unknown)
        result["state"] = "incomplete" if unknown else "complete" if self.apply else "planned"
        # All maps must be inventoried before any can be retired. Unrecognized
        # maps may still reference a blob, so incomplete scans retain everything.
        if unknown:
            return
        if sum(entry.logical for entry in maps) > 64 * 1024**2:
            raise RunnerError("scan_limit", 1)
        references = Counter()
        for entry in maps:
            scan.check()
            try:
                saved = json.loads(runner_ops.read_bounded(entry.path, limit=1024**2))
                names, complete = gc_map_artifacts(saved)
            except (ValueError, RecursionError, OSError):
                result["state"] = "incomplete"
                return
            references.update(names)
            maps[entry] = (names, complete)

        caps = {"max_age_s": 86400, "max_bytes": 128 * GIB, "max_entries": 1000000}
        caps.update(self.policy.get("lake_cache", {}))
        cutoff = time.time() - caps["max_age_s"]
        remaining_count, remaining_bytes = len(entries), result["logical_bytes"]
        selected_maps, selected_blobs = [], []
        for entry in sorted(maps, key=lambda item: item.modified):
            names, complete = maps[entry]
            if not complete or not names or entry.modified > cutoff:
                continue
            if any(name not in artifacts or not scan.file_ok(artifacts[name][0])
                   or artifacts[name][1].modified > cutoff for name in names):
                continue
            last = [artifacts[name][1] for name in sorted(names) if references[name] == 1]
            if len(selected_maps) + len(selected_blobs) + 1 + len(last) > self.moves_left:
                result["state"] = "incomplete"
                continue
            selected_maps.append(entry)
            selected_blobs.extend(last)
            references.subtract(names)
            remaining_count -= 1 + len(last)
            remaining_bytes -= entry.logical + sum(item.logical for item in last)
        if remaining_count > caps["max_entries"] or remaining_bytes > caps["max_bytes"]:
            result["state"] = "incomplete"
        for entry in (*selected_maps, *selected_blobs):
            self.move(entry, result)

    def mirror(self, root, settings):
        from qatlib.env.workspace import _mirror_repo_state, mirror_lock_path
        from qatlib.env import supervisor

        scan = self.scan
        packages = root / ".lake" / "packages"
        entries = []
        unknown = False
        if _managed_directory(packages, scan):
            for path, info in scan.entries(packages):
                if not runner_ops.INSTANCE_ID.fullmatch(path.name) or not scan.directory_ok(info):
                    unknown = True
                    continue
                sizes = scan.tree(path, info)
                if sizes is None:
                    unknown = True
                else:
                    entries.append(Entry(path, info.st_mtime, *sizes))
        result = self.record("mirror", entries, unknown=unknown)
        limits = self.policy.get("mirror", {})
        if (result["entries"] > limits.get("max_entries", 256)
                or result["logical_bytes"] > limits.get("max_bytes", 64 * GIB)):
            result["state"] = "incomplete"
        if not self.apply or not settings["mirror_fetch"]:
            return
        valid_repos = {entry.path.name: entry.path for entry in entries}
        env = {key: value for key, value in os.environ.items()
               if key in {"HOME", "PATH", "SSH_AUTH_SOCK", "XDG_CONFIG_HOME",
                          "https_proxy", "http_proxy", "no_proxy", "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY"}}
        env.update(GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0", GIT_ASKPASS="/usr/bin/false",
                   GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null", LC_ALL="C")
        with _lock(root / ".lock", scan.uid, create=True):
            lock_dir = root / ".qatlib-locks"
            lock_dir.mkdir(mode=0o700, exist_ok=True)
            if not _managed_directory(lock_dir, scan):
                raise RunnerError("invalid_path")
            for name in settings["mirror_repos"]:
                repo = valid_repos.get(name)
                if repo is None or not _managed_directory(repo / ".git", scan):
                    result["state"] = "incomplete"
                    continue
                with _lock(mirror_lock_path(root, name), scan.uid, create=True):
                    scan.check()
                    valid, origin = _mirror_repo_state(repo, env, deadline=scan.deadline)
                    if not valid or origin == repo or (repo / ".git/objects/info/alternates").exists():
                        result["state"] = "incomplete"
                        continue
                    scan.check()
                    completed = supervisor.run(
                        ["git", "-C", str(repo), "-c", "maintenance.auto=false", "fetch", "--quiet",
                         "--no-prune", "--no-tags", "--no-auto-gc", "--no-write-fetch-head", "--refmap=",
                         "origin", "refs/heads/*:refs/remotes/origin/*"],
                        env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        timeout=max(0.001, scan.deadline - time.monotonic()), grace=0.2,
                    )
                    if completed.returncode:
                        result["state"] = "incomplete"


def _managed_directory(path, scan):
    if str(path) in scan.mounts:
        raise RunnerError("invalid_path")
    try:
        with runner_ops.directory(path) as fd:
            if not scan.directory_ok(os.fstat(fd)):
                raise RunnerError("invalid_path")
    except FileNotFoundError:
        return False
    return True


def _mounts(lane):
    with Path("/proc/self/mountinfo").open("rb") as stream:
        raw = stream.read(4 * 1024**2 + 1)
    if len(raw) > 4 * 1024**2:
        raise RunnerError("scan_limit", 1)
    result = set()
    for line in raw.splitlines():
        mount = os.fsdecode(re.sub(rb"\\([0-7]{3})", lambda match: bytes([int(match[1], 8)]), line.split()[4]))
        if mount != str(lane) and Path(mount).is_relative_to(lane):
            result.add(mount)
    return result


def _space(root, settings):
    with runner_ops.directory(root) as fd:
        stats = os.fstatvfs(fd)
    fragment = stats.f_frsize or stats.f_bsize
    used = stats.f_blocks - stats.f_bavail
    inodes_used = stats.f_files - stats.f_favail
    pressure = (bool(stats.f_blocks) and used * 100 >= settings["disk_max_percent"] * stats.f_blocks
                or bool(stats.f_files) and inodes_used * 100 >= settings["inode_max_percent"] * stats.f_files)
    return {"total_bytes": stats.f_blocks * fragment, "available_bytes": stats.f_bavail * fragment,
            "inodes_available": stats.f_favail if stats.f_files else None}, pressure


def _identity(cfg):
    uid = os.geteuid()
    gid = None
    expected = cfg.get("runner_uid", uid)
    if cfg["mode"] == "system":
        import grp
        import pwd

        try:
            account = pwd.getpwnam(cfg["runner_user"])
            group = grp.getgrnam(cfg["runner_group"]).gr_gid
            gid = grp.getgrnam(cfg["observer"]["group"]).gr_gid
        except KeyError:
            raise RunnerError("invalid_identity", 1) from None
        if uid != account.pw_uid or os.getegid() != group or gid not in {group, *os.getgroups()}:
            raise RunnerError("invalid_identity", 1)
    if uid == 0 or os.getuid() != uid or uid != expected:
        raise RunnerError("invalid_identity", 1)
    return uid, gid


def _publish(root, result, uid, gid):
    path = root / "status.json"
    with runner_ops.status_directory(root, uid, gid) as parent, \
            _lock(root / ".status.lock", uid, create=True, wait=2, parent=parent):
        try:
            previous = runner_ops.read_snapshot(path)
        except (FileNotFoundError, ValueError, RecursionError):
            previous = None
        now = runner_ops.timestamp()
        success = now if result["state"] == "completed" else (
            previous["maintenance"].get("last_success_at") if previous else None)
        if success is not None and success > now:
            success = None
        reason = next(iter(result["reasons"]), None)
        health = "healthy" if reason is None else "blocked" if reason == "storage_pressure" else "degraded"
        value = {
            "schema_version": 1, "sampled_at": now, "producer_version": runner_ops.producer_version(),
            "health": health,
            "maintenance": {"last_attempt_at": now, "last_success_at": success, "state": result["state"],
                            "reason": reason, "trash_moved_bytes_estimate": sum(
                                stats["trash_moved_bytes_estimate"] for stats in result["categories"].values())},
            "storage": {kind: {key: stats[key] for key in runner_ops.MEASUREMENTS}
                        for kind, stats in result["categories"].items()},
        }
        if space := result["space_after"]:
            before = result["space_before"] or {}
            value["storage"]["lane"] = {**space, "available_bytes_before": before.get("available_bytes"),
                                        "inodes_available_before": before.get("inodes_available")}
        runner_ops.write_snapshot(root, value, uid=uid, gid=gid)


def _retention(settings, lane, uid, *, apply, result):
    deadline = time.monotonic() + settings["timeout_s"]
    with runner_ops.directory(lane) as fd:
        info = os.fstat(fd)
    if not _safe_info(info, uid):
        raise RunnerError("invalid_path")
    scan = Scan(settings["scan_limit"], deadline, uid, info.st_dev, _mounts(lane))
    roots = {kind: Path(settings[kind]) for kind in runner_ops.CATEGORIES if kind in settings}
    result["space_before"], _ = _space(lane, settings)
    try:
        if apply and settings["coordination"] == "observe":
            raise Deferred("coordination_required")
        with ExitStack() as activity_scope, ExitStack() as cache_scope:
            if activity := settings.get("activity_lock"):
                activity_scope.enter_context(_lock(Path(activity), uid, create=apply))
            roots = {kind: root for kind, root in roots.items() if _managed_directory(root, scan)}
            if cache := roots.get("lake_cache"):
                cache_scope.enter_context(_lock(cache / ".fetch.lock", uid, create=apply))
            processes = _process_check(scan) if apply else []
            collection = Retention(scan, settings, apply=apply, processes=processes)
            result["categories"] = collection.results
            for kind, lock_name in (("doc_index", ".source.lock"), ("checkpoints", ".fetch.lock"),
                                    ("tmp", None), ("lake_cache", None)):
                if kind in roots:
                    with ExitStack() as category:
                        if lock_name:
                            category.enter_context(_lock(roots[kind] / lock_name, uid, create=apply))
                        getattr(collection, kind)(roots[kind])
            # The mirror's own root/per-repository locks are acquired separately
            # from the Lake cache lock. The lane remains frozen during fetch.
            cache_scope.close()
            if mirror := roots.get("mirror"):
                collection.mirror(mirror, settings)
    finally:
        result["space_after"], pressure = _space(lane, settings)
        if pressure:
            result["reasons"].append("storage_pressure")


def maintain(config_path, apply=False):
    result = {"schema_version": 1, "state": "failed", "categories": {name: _result() for name in runner_ops.CATEGORIES},
              "snapshot_written": False, "reasons": [], "space_before": None, "space_after": None}
    try:
        cfg = runner_ops.load_config(config_path)
        if not sys.platform.startswith("linux"):
            raise RunnerError("unsupported_platform", 1)
        uid, gid = _identity(cfg)
    except RunnerError as error:
        result["reasons"].append(str(error))
        return error.exit_code, result

    settings = cfg["maintenance"]
    status_dir = Path(cfg["status_dir"])
    lane = Path(settings.get("lane_root", status_dir))
    try:
        _retention(settings, lane, uid, apply=apply, result=result)
        result["state"] = "completed" if apply else "planned"
        if any(stats["state"] == "incomplete" for stats in result["categories"].values()):
            result["reasons"].append("incomplete")
        code = 0
    except RunnerError as error:
        result["state"] = "deferred" if error.exit_code == 75 else "failed"
        result["reasons"].insert(0, str(error))
        code = error.exit_code
    except subprocess.TimeoutExpired:
        result["reasons"].insert(0, "timeout")
        code = 124
    except (OSError, RuntimeError, ValueError):
        result["reasons"].insert(0, "io_failed")
        code = 1
    if apply:
        try:
            _publish(status_dir, result, uid, gid)
            result["snapshot_written"] = True
        except (OSError, ValueError, OverflowError):
            result["reasons"].append("snapshot_write_failed")
            if not code:
                result["state"], code = "failed", 1
    return code, result
