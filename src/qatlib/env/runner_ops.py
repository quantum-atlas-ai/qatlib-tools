"""Validated deployment input and non-secret Runner status."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import sys
import time
import tomllib
from uuid import uuid4

from qatlib import distribution_version

LIMIT = 64 * 1024
MAX_NUMBER = 2**63 - 1
STATES = {"healthy", "degraded", "blocked"}
CATEGORIES = ("doc_index", "checkpoints", "tmp", "lake_cache", "mirror")
REASONS = {
    "active_job", "active_process", "coordination_required", "maintenance_busy",
    "invalid_path", "invalid_config", "invalid_identity", "unsupported_platform",
    "scan_limit", "trash_failed", "io_failed", "snapshot_write_failed",
    "storage_pressure", "incomplete", "timeout", "snapshot_missing", "snapshot_invalid",
    "snapshot_stale",
}
UNIT_ID = re.compile(r"[a-z][a-z0-9-]{0,47}")
SLICE_NAME = re.compile(r"(?=.{1,48}\.slice\Z)[a-z](?:[a-z0-9]|\\x2d)*(?:-(?:[a-z0-9]|\\x2d)+)*\.slice")
INSTANCE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
ACCOUNT = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
COMPONENT = re.compile(r"[A-Za-z0-9._-]+")
UNIT_RESOURCES = ("cpu_quota", "memory_high", "memory_max", "memory_swap_max", "tasks_max", "io_weight")
RUNNER_SERVICE_DIRECTIVES = {
    "restart": "Restart",
    "restart_sec": "RestartSec",
    "kill_signal": "KillSignal",
    "timeout_stop_sec": "TimeoutStopSec",
    "kill_mode": "KillMode",
    "cpu_weight": "CPUWeight",
    "nice": "Nice",
    "io_scheduling_class": "IOSchedulingClass",
    "io_scheduling_priority": "IOSchedulingPriority",
    "environment_file": "EnvironmentFile",
}
SYSTEM_DIRS = (
    "/bin", "/boot", "/dev", "/etc", "/lib", "/lib32", "/lib64", "/libx32",
    "/opt", "/proc", "/run", "/sbin", "/sys", "/usr", "/var/cache", "/var/lib", "/var/log", "/var/run", "/var/spool",
)
MEASUREMENTS = ("entries", "logical_bytes", "allocated_bytes_estimate", "trash_moved_bytes_estimate")


class RunnerError(ValueError):
    def __init__(self, reason, exit_code=2):
        super().__init__(reason)
        self.exit_code = exit_code


def _require(condition, reason="invalid_config"):
    if not condition:
        raise RunnerError(reason)


def _table(value, *, required=(), optional=()):
    _require(isinstance(value, dict) and set(required) <= value.keys()
             and value.keys() <= set(required) | set(optional))
    return value


def _integer(value, lower=0, upper=MAX_NUMBER):
    _require(type(value) is int and lower <= value <= upper)
    return value


def _choice(value, choices):
    _require(isinstance(value, str) and value in choices)
    return value


def _match(value, pattern):
    _require(isinstance(value, str) and pattern.fullmatch(value))
    return value


def _deployment_path(value):
    _require(isinstance(value, str) and value.startswith("/") and len(value) <= 1024)
    parts = value[1:].split("/")
    _require(all(COMPONENT.fullmatch(part) and part not in {".", ".."} for part in parts))
    return value


def _validate_runner_service(settings):
    if "environment_file" in settings:
        _deployment_path(settings["environment_file"])
    for key, choices in (("restart", {"on-failure", "always"}), ("kill_signal", {"SIGTERM", "SIGINT"}),
                         ("kill_mode", {"control-group", "mixed"}),
                         ("io_scheduling_class", {"best-effort", "idle"})):
        if key in settings:
            _choice(settings[key], choices)
    for key, low, high in (("restart_sec", 1, 300), ("cpu_weight", 1, 10000),
                           ("nice", -20, 19), ("io_scheduling_priority", 0, 7)):
        if key in settings:
            _integer(settings[key], low, high)
    if "timeout_stop_sec" in settings:
        timeout = settings["timeout_stop_sec"]
        if isinstance(timeout, str):
            _match(timeout, re.compile(r"[1-9][0-9]{0,2}(?:s|min)"))
            timeout = int(timeout[:-3]) * 60 if timeout.endswith("min") else int(timeout[:-1])
        _integer(timeout, 30, 900)


def _within(path, root):
    return PurePosixPath(path).is_relative_to(root)


def _resource_value(value, pattern):
    return _match(value, re.compile(pattern))


def resource_directives(*, cpu_quota=None, memory_high=None, memory_max=None,
                        memory_swap_max=None, tasks_max=None, io_weight=None):
    """Render the same systemd resource values for staged and legacy units."""
    directives = []
    for key, value in (("CPUQuota", cpu_quota), ("MemoryHigh", memory_high), ("MemoryMax", memory_max),
                       ("MemorySwapMax", memory_swap_max)):
        if value is not None:
            suffix = r"%" if key == "CPUQuota" else r"[%KMGTPE]?"
            pattern = rf"(?:infinity|[0-9]+(?:\.[0-9]+)?{suffix})"
            directives.append(f"{key}={_resource_value(value, pattern)}")
    if tasks_max is not None:
        directives.append(f"TasksMax={_integer(tasks_max, 1, 2**31 - 1)}")
    if io_weight is not None:
        directives.append(f"IOWeight={_integer(io_weight, 1, 10000)}")
    return "".join(line + "\n" for line in directives)


def redirected(info):
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def absolute(path):
    path = Path(path)
    _require(".." not in path.parts and (not path.anchor or path.is_absolute()), "invalid_path")
    if os.name == "nt":
        _require(not path.drive or re.fullmatch(r"[A-Za-z]:", path.drive), "invalid_path")
        parts = path.parts[1:] if path.anchor else path.parts
        _require(all(":" not in part and not part.endswith((".", " ")) and not Path(part).is_reserved()
                     for part in parts), "invalid_path")
    return Path.cwd() / path


@contextmanager
def directory(path):
    """Pin POSIX parent directories without following any links."""
    path = absolute(path)
    if os.name == "nt":
        for parent in (*reversed(path.parents), path):
            info = parent.lstat()
            _require(stat.S_ISDIR(info.st_mode) and not redirected(info), "invalid_path")
        yield None
        return
    flags = getattr(os, "O_PATH", os.O_RDONLY) | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path.anchor, flags)
    try:
        for part in path.parts[1:]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def read_bounded(path, *, limit=LIMIT, private=False):
    path = absolute(path)
    if os.name == "nt":
        from qatlib.env.backends.windows_paths import read_bounded_file

        return read_bounded_file(path, limit)
    with directory(path.parent) as parent:
        item = path.name
        before = os.stat(item, dir_fd=parent, follow_symlinks=False)
        _require(stat.S_ISREG(before.st_mode) and not redirected(before) and before.st_nlink == 1
                 and before.st_size <= limit, "invalid_path")
        if private:
            _require(stat.S_IMODE(before.st_mode) in {0o600, 0o640}
                     and before.st_uid == os.fstat(parent).st_uid, "invalid_path")
            if stat.S_IMODE(before.st_mode) == 0o640:
                _require(before.st_gid == os.fstat(parent).st_gid, "invalid_path")
        flags = (os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
                 | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(os.open(item, flags, dir_fd=parent), "rb") as stream:
            info = os.fstat(stream.fileno())
            _require(not redirected(info) and _file_identity(info) == _file_identity(before), "invalid_path")
            raw = stream.read(limit + 1)
            _require(len(raw) <= limit and len(raw) == info.st_size, "invalid_path")
            after = os.fstat(stream.fileno())
            _require(_file_identity(after) == _file_identity(info), "invalid_path")
    return raw


def _file_identity(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid,
            info.st_nlink, info.st_size, info.st_mtime_ns)


def _maintenance(value):
    defaults = {"interval_hours": 2, "timeout_s": 900, "disk_max_percent": 90, "inode_max_percent": 90,
                "scan_limit": 100000, "move_limit": 256, "coordination": "observe", "storage_policy": {}}
    cfg = {**defaults, **_table(value, optional=(*defaults, "activity_lock", "lane_root", *CATEGORIES,
                                               "mirror_fetch", "mirror_repos"))}
    for name, low, high in (("interval_hours", 1, 6), ("timeout_s", 1, 3600), ("disk_max_percent", 1, 100),
                            ("inode_max_percent", 1, 100), ("scan_limit", 1, 1000000), ("move_limit", 1, 10000)):
        _integer(cfg[name], low, high)
    _choice(cfg["coordination"], {"observe", "managed", "drained"})
    for name in ("activity_lock", "lane_root", *CATEGORIES):
        if name in cfg:
            _deployment_path(cfg[name])
    if "lane_root" in cfg:
        lane = cfg["lane_root"]
        _require(not any(_within(lane, parent) for parent in SYSTEM_DIRS if parent not in {"/var/lib", "/run", "/opt"}))
        for name in ("activity_lock", *CATEGORIES):
            if name in cfg:
                _require(cfg[name] != lane and _within(cfg[name], lane))
    else:
        _require(not any(name in cfg for name in ("activity_lock", *CATEGORIES)))
    if cfg["coordination"] != "observe":
        _require("activity_lock" in cfg and "lane_root" in cfg)
    if "checkpoints" in cfg and "lake_cache" in cfg:
        _require(cfg["checkpoints"] == cfg["lake_cache"] + "/checkpoints")
    if "lake_cache" in cfg:
        cfg.setdefault("checkpoints", cfg["lake_cache"] + "/checkpoints")
    for index, name in enumerate(CATEGORIES):
        for other in CATEGORIES[index + 1:]:
            if name in cfg and other in cfg and (name, other) != ("checkpoints", "lake_cache"):
                _require(not _within(cfg[name], cfg[other]) and not _within(cfg[other], cfg[name]))
    if "activity_lock" in cfg:
        _require(all(not _within(cfg["activity_lock"], cfg[name]) for name in CATEGORIES if name in cfg))
    limits = _table(cfg["storage_policy"], optional=CATEGORIES)
    for kind, budget in limits.items():
        keys = ["max_entries", "max_bytes"]
        if kind != "mirror":
            keys.append("max_age_s")
        if kind == "tmp":
            keys.append("min_age_s")
        _table(budget, optional=keys)
        _require(kind in cfg)
        for field, val in budget.items():
            maximum = {"max_age_s": 7 * 86400, "max_bytes": 32 * 1024**3}.get(field, MAX_NUMBER)
            _integer(val, 1 if field == "min_age_s" else 0, maximum if kind == "checkpoints" else MAX_NUMBER)
    cfg.setdefault("mirror_fetch", False)
    cfg.setdefault("mirror_repos", [])
    _require(type(cfg["mirror_fetch"]) is bool and isinstance(cfg["mirror_repos"], list)
             and len(cfg["mirror_repos"]) <= 256)
    for repo in cfg["mirror_repos"]:
        _match(repo, INSTANCE_ID)
    _require(len(set(cfg["mirror_repos"])) == len(cfg["mirror_repos"]))
    if cfg["mirror_fetch"]:
        _require("mirror" in cfg and cfg["mirror_repos"])
    return cfg


def _validate_control(value, cfg):
    _table(value, required=("enabled",), optional=("group", "exec_dir", "instances", "verbs"))
    _require(type(value["enabled"]) is bool)
    if not value["enabled"]:
        _require(value.keys() == {"enabled"})
        return None
    _require(cfg["mode"] == "system")
    _table(value, required=("enabled", "group", "exec_dir", "instances", "verbs"))
    _match(value["group"], ACCOUNT)
    root = _deployment_path(value["exec_dir"])
    _require(_within(root, "/usr/local/libexec") or _within(root, "/opt"))
    instance_ids = {item["id"] for item in cfg["instances"]}
    for key, permitted in (("instances", instance_ids), ("verbs", {"start", "stop", "restart", "maintain"})):
        items = value[key]
        _require(isinstance(items, list) and all(isinstance(item, str) and item in permitted for item in items)
                 and len(set(items)) == len(items))
    _require(value["verbs"] and (value["instances"] or value["verbs"] == ["maintain"]))
    return value


def load_config(path):
    try:
        cfg = tomllib.loads(read_bounded(path).decode())
        _table(cfg, required=("schema_version", "mode", "tenant_id", "unit_prefix", "qatlib_executable",
                              "status_dir"),
               optional=("runner_uid", "runner_user", "runner_group", "scope_slice", "slice_resources", "instances",
                         "maintenance", "observer", "control", "maintenance_unit_prefix", *RUNNER_SERVICE_DIRECTIVES))
        _integer(cfg["schema_version"], 1, 1)
        _choice(cfg["mode"], {"user", "system"})
        _match(cfg["tenant_id"], UNIT_ID)
        _match(cfg["unit_prefix"], UNIT_ID)
        if "maintenance_unit_prefix" in cfg:
            _match(cfg["maintenance_unit_prefix"], UNIT_ID)
        _validate_runner_service(cfg)
        for key in ("status_dir", "qatlib_executable"):
            _deployment_path(cfg[key])
        if "runner_uid" in cfg:
            _integer(cfg["runner_uid"], 1, 2**32 - 2)
        if cfg["mode"] == "system":
            for key in ("runner_user", "runner_group"):
                _require(_match(cfg.get(key), ACCOUNT) != "root")
        else:
            _require("runner_user" not in cfg and "runner_group" not in cfg)
        if "scope_slice" in cfg:
            _match(cfg["scope_slice"], SLICE_NAME)
        if "slice_resources" in cfg:
            _require("scope_slice" in cfg)
            resource_directives(**_table(cfg["slice_resources"], optional=UNIT_RESOURCES))
        instances = cfg.setdefault("instances", [])
        _require(isinstance(instances, list) and len(instances) <= 128)
        seen = set()
        for instance in instances:
            _table(instance, required=("id", "backend", "class", "state_dir", "launcher"),
                   optional=("resources", "launcher_mode", *RUNNER_SERVICE_DIRECTIVES))
            identity = _match(instance["id"], INSTANCE_ID)
            _require(identity not in seen)
            seen.add(identity)
            _choice(instance["backend"], {"github", "gitea"})
            if "launcher_mode" in instance:
                modes = {"wrapper", "daemon-binary"} if instance["backend"] == "gitea" else {"wrapper"}
                _choice(instance["launcher_mode"], modes)
            _validate_runner_service(instance)
            _choice(instance["class"], {"light", "heavy"})
            for key in ("state_dir", "launcher"):
                _deployment_path(instance[key])
            resources = _table(instance.get("resources", {}), optional=UNIT_RESOURCES)
            resource_directives(**resources)
            _require(not _within(cfg["status_dir"], instance["state_dir"]))
        cfg["maintenance"] = _maintenance(cfg.get("maintenance", {}))
        _require(all(not _within(cfg["status_dir"], cfg["maintenance"][name])
                     and not _within(cfg["maintenance"][name], cfg["status_dir"])
                     for name in CATEGORIES if name in cfg["maintenance"]))
        if "observer" in cfg:
            _require(cfg["mode"] == "system")
            _table(cfg["observer"], required=("group",))
            _match(cfg["observer"]["group"], ACCOUNT)
        if cfg["mode"] == "system":
            status = PurePosixPath(cfg["status_dir"])
            _require("observer" in cfg and status.name == cfg["tenant_id"] and len(status.parts) >= 4
                     and str(status.parent) not in SYSTEM_DIRS)
        cfg["control"] = _validate_control(cfg.get("control", {"enabled": False}), cfg)
    except (ValueError, OSError, RecursionError, OverflowError):
        raise RunnerError("invalid_config") from None
    return cfg


def timestamp(epoch=None):
    dt = datetime.fromtimestamp(time.time() if epoch is None else epoch, timezone.utc)
    return dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _date(value):
    _match(value, re.compile(r"20[0-9]{2}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z"))
    return datetime.fromisoformat(value[:-1] + "+00:00").timestamp()


def _optional_measurements(value, keys):
    _table(value, optional=keys)
    for item in value.values():
        if item is not None:
            _integer(item)


def validate_snapshot(value):
    _table(value, required=("schema_version", "sampled_at", "health", "maintenance"),
           optional=("producer_version", "storage", "slots", "network", "recent"))
    _integer(value["schema_version"], 1, 1)
    sampled = _date(value["sampled_at"])
    _choice(value["health"], STATES)
    if "producer_version" in value:
        _match(value["producer_version"], re.compile(r"[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}"))
    maintenance = _table(value["maintenance"], required=("state",),
                         optional=("last_attempt_at", "last_success_at", "reason", "trash_moved_bytes_estimate"))
    _choice(maintenance["state"], {"completed", "deferred", "failed"})
    for key in ("last_attempt_at", "last_success_at"):
        if maintenance.get(key) is not None:
            _require(_date(maintenance[key]) <= sampled)
    if maintenance.get("reason") is not None:
        _choice(maintenance["reason"], REASONS)
    if maintenance.get("trash_moved_bytes_estimate") is not None:
        _integer(maintenance["trash_moved_bytes_estimate"])
    for kind, stats in _table(value.get("storage", {}), optional=("lane", *CATEGORIES)).items():
        keys = ("total_bytes", "available_bytes", "inodes_available", "available_bytes_before",
                "inodes_available_before") if kind == "lane" else MEASUREMENTS
        _optional_measurements(stats, keys)
    for slot in _table(value.get("slots", {}), optional=("light", "heavy")).values():
        _table(slot, optional=("total", "busy", "cpu_cores", "memory_max_bytes", "preflight"))
        _optional_measurements({k: v for k, v in slot.items() if k != "preflight"},
                               ("total", "busy", "cpu_cores", "memory_max_bytes"))
        if slot.get("preflight") is not None:
            _choice(slot["preflight"], {"checks_passed", "blocked", "unknown"})
    for key, item in _table(value.get("network", {}), optional=("proxy", "direct", "last_sample_at")).items():
        if item is not None:
            if key == "last_sample_at":
                _require(_date(item) <= sampled)
            else:
                _choice(item, {"reachable", "unreachable", "unknown", "skipped"})
    recent = _table(value.get("recent", {}), optional=("window_s", "oom", "phase_timeout", "restart", "source"))
    _optional_measurements({k: v for k, v in recent.items() if k != "source"},
                           ("window_s", "oom", "phase_timeout", "restart"))
    if recent.get("source") is not None:
        _choice(recent["source"], {"structured_events", "unknown"})
    return value


def read_snapshot(path):
    def unique_fields(pairs):
        result = dict(pairs)
        _require(len(result) == len(pairs), "snapshot_invalid")
        return result

    return validate_snapshot(json.loads(read_bounded(path, private=True), object_pairs_hook=unique_fields))


def doctor(path, max_age, *, now=None):
    result = {"schema_version": 1, "state": "unavailable", "age_s": None, "snapshot": None, "reasons": []}
    try:
        snapshot = read_snapshot(path)
        age = (time.time() if now is None else now) - _date(snapshot["sampled_at"])
        _require(age >= -1, "snapshot_invalid")
    except FileNotFoundError:
        result["reasons"] = ["snapshot_missing"]
    except (OSError, ValueError, RecursionError, OverflowError):
        result["reasons"] = ["snapshot_invalid"]
    else:
        result.update(age_s=max(0, int(age)), snapshot=snapshot)
        if age > max_age:
            result.update(state="stale", reasons=["snapshot_stale"])
        else:
            reason = snapshot["maintenance"].get("reason")
            result.update(state=snapshot["health"], reasons=[reason] if reason else [])
            return int(result["state"] == "blocked"), result
    return 69, result


def producer_version():
    match = re.match(r"^[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}", distribution_version())
    return match[0] if match else "0.0.0"


@contextmanager
def status_directory(status_dir, uid, gid):
    if gid is not None:
        with directory(status_dir.parent) as fd:
            info = os.fstat(fd)
            _require(info.st_uid == 0 and stat.S_IMODE(info.st_mode) == 0o711, "invalid_path")
    with directory(status_dir) as parent:
        info = os.fstat(parent)
        _require(info.st_uid == uid and stat.S_IMODE(info.st_mode) == (0o700 if gid is None else 0o2750)
                 and (gid is None or info.st_gid == gid), "invalid_path")
        yield parent


def write_snapshot(status_dir, value, *, uid, gid=None):
    validate_snapshot(value)
    status_dir = absolute(status_dir)
    with status_directory(status_dir, uid, gid) as parent:
        mode = 0o600 if gid is None else 0o640
        with _directory_sync(parent) as sync_fd:
            temp = ".status-" + uuid4().hex
            with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                   0o600, dir_fd=parent), "wb") as stream:
                if gid is not None:
                    os.fchown(stream.fileno(), -1, gid)
                os.fchmod(stream.fileno(), mode)
                stream.write(json.dumps(value, separators=(",", ":"), allow_nan=False).encode() + b"\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, "status.json", src_dir_fd=parent, dst_dir_fd=parent)
            os.fsync(sync_fd)


@contextmanager
def _directory_sync(parent):
    fd = os.open(".", os.O_RDONLY | os.O_DIRECTORY, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def _control_files(control, prefix, tenant, maintenance):
    namespace = f"org.qatlib.runner.{tenant}.{prefix}"
    actions = []
    for verb in control["verbs"]:
        if verb == "maintain":
            actions.append((verb, "start", maintenance))
        else:
            for instance in control["instances"]:
                # Hex keeps action IDs distinct even for dotted/underscored instance IDs.
                actions.append((verb + "-" + instance.encode().hex(), verb, f"{prefix}-runner@{instance}.service"))
    files = {}
    rules = ["polkit.addRule(function(action, subject) {"]
    policy = ['<?xml version="1.0" encoding="UTF-8"?>',
              '<!DOCTYPE policyconfig PUBLIC "-//freedesktop//DTD polkit Policy Configuration 1.0//EN"',
              ' "http://www.freedesktop.org/software/polkit/policyconfig-1.dtd">',
              "<policyconfig>"]
    for name, verb, unit in actions:
        filename = f"{tenant}.{prefix}.{name}"
        action = f"{namespace}.{name}"
        program = f"{control['exec_dir']}/{filename}"
        files[f"libexec/{filename}"] = ((
            "#!/bin/sh\n"
            '[ "$#" -eq 0 ] || exit 64\n'
            "cd / || exit 1\n"
            "umask 077\n"
            "exec /usr/bin/env -i PATH=/usr/bin:/bin LC_ALL=C "
            f"/usr/bin/systemctl --system --no-ask-password --job-mode=fail {verb} {unit}\n"
        ), 0o755)
        rules.extend([
            f'  if (action.id === "{action}") {{',
            f'    if (action.lookup("program") === "{program}" && action.lookup("user") === "root" &&',
            f'        subject.isInGroup("{control["group"]}")) return polkit.Result.YES;',
            "    return polkit.Result.NO;",
            "  }",
        ])
        policy.extend([
            f'  <action id="{action}">',
            "    <description>Control one managed Runner unit</description>",
            "    <message>Authorization is required to control this Runner unit</message>",
            "    <defaults><allow_any>no</allow_any><allow_inactive>no</allow_inactive>"
            "<allow_active>no</allow_active></defaults>",
            f'    <annotate key="org.freedesktop.policykit.exec.path">{program}</annotate>',
            "  </action>",
        ])
    rules.extend(["});", ""])
    policy.extend(["</policyconfig>", ""])
    files[f"polkit/{namespace}.policy"] = ("\n".join(policy), 0o644)
    files[f"polkit/40-{namespace}.rules"] = ("\n".join(rules), 0o644)
    return files


def _runner_service_directives(settings):
    return "".join(f"{directive}={settings[key]}\n" for key, directive in RUNNER_SERVICE_DIRECTIVES.items()
                   if key in settings)


def deployment_files(cfg, config_path):
    prefix = cfg["unit_prefix"]
    template = prefix + "-runner@.service"
    maintenance_prefix = cfg.get("maintenance_unit_prefix", prefix)
    maintenance = maintenance_prefix + "-maint.service"
    timer = maintenance_prefix + "-maint.timer"
    system = cfg["mode"] == "system"
    identity = f'User={cfg["runner_user"]}\nGroup={cfg["runner_group"]}\n' if system else ""
    slice_setting = f'Slice={cfg["scope_slice"]}\n' if "scope_slice" in cfg else ""
    hardening = "NoNewPrivileges=yes\nUMask=0077\n"
    template_service = _runner_service_directives({"kill_mode": "control-group", **cfg})
    activity = cfg["maintenance"].get("activity_lock")
    activity_env = f"Environment=QATLIB_RUNNER_ACTIVITY_LOCK={activity}\n" if activity else ""
    if tmp := cfg["maintenance"].get("tmp"):
        activity_env += f"Environment=QATLIB_RUNNER_TMP={tmp}\n"
    warnings = []
    files = {
        template: (
            "[Unit]\nDescription=Managed Runner %i\n[Service]\n"
            f"{identity}{slice_setting}{hardening}{template_service}{activity_env}"
            "ExecStart=/usr/bin/false\nStandardOutput=null\nStandardError=null\n"
            f"[Install]\nWantedBy={'multi-user' if system else 'default'}.target\n", 0o644
        ),
        maintenance: (
            "[Unit]\nDescription=Managed Runner maintenance\n[Service]\nType=oneshot\n"
            f"{identity}{slice_setting}{hardening}KillMode=control-group\n"
            + (f'SupplementaryGroups={cfg["observer"]["group"]}\n' if system else "")
            + f'TimeoutStartSec={cfg["maintenance"]["timeout_s"] + 10}\nSuccessExitStatus=75\n'
            f'ExecStart={cfg["qatlib_executable"]} runner maintain --config {config_path} --apply --json\n', 0o644
        ),
        timer: (
            "[Unit]\nDescription=Schedule managed Runner maintenance\n[Timer]\n"
            f'OnCalendar=*-*-* 00/{cfg["maintenance"]["interval_hours"]}:00:00\n'
            f"RandomizedDelaySec=5min\nPersistent=true\nUnit={maintenance}\n"
            "[Install]\nWantedBy=timers.target\n", 0o644
        ),
    }
    if "scope_slice" in cfg:
        files[cfg["scope_slice"]] = (
            "[Unit]\nDescription=Managed Runner resource slice\n[Slice]\n"
            + resource_directives(**cfg.get("slice_resources", {})), 0o644
        )
    restart_defaults = {key: value for key, value in (("restart", "on-failure"), ("restart_sec", 10))
                        if key not in cfg}
    for instance in cfg["instances"]:
        name = f'{prefix}-runner@{instance["id"]}.service.d/instance.conf'
        daemon = instance["backend"] == "gitea" and instance.get("launcher_mode", "daemon-binary") == "daemon-binary"
        args = " daemon" if daemon else ""
        # EnvironmentFile is repeatable in systemd. Reset the inherited list for an instance override.
        reset_env_file = "EnvironmentFile=\n" if "environment_file" in cfg and "environment_file" in instance else ""
        files[name] = (
            f'[Service]\nWorkingDirectory={instance["state_dir"]}\n'
            f'ExecStart=\nExecStart={instance["launcher"]}{args}\n'
            f"{reset_env_file}{_runner_service_directives({**restart_defaults, **instance})}"
            + resource_directives(**instance.get("resources", {})), 0o644
        )
    if system:
        layout = {
            "parent": {"path": str(PurePosixPath(cfg["status_dir"]).parent), "mode": "0711", "owner": "root"},
            "directory": {"path": cfg["status_dir"], "mode": "2750", "owner": cfg["runner_user"],
                          "group": cfg["observer"]["group"]},
            "file": {"name": "status.json", "mode": "0640", "owner": cfg["runner_user"],
                     "group": cfg["observer"]["group"]},
        }
        files["status-layout.json"] = (json.dumps(layout, indent=2) + "\n", 0o644)
        warnings.append("provision_status_directory")
    else:
        warnings.extend(("provision_private_status_directory", "enable_linger_if_needed"))
    if cfg["maintenance"]["coordination"] == "observe":
        warnings.append("maintenance_observe_only")
    if cfg["control"]:
        files.update(_control_files(cfg["control"], prefix, cfg["tenant_id"], maintenance))
        warnings.append("install_control_as_root")
    return files, warnings


def render(config_path, output, *, installed_config=None):
    cfg = load_config(config_path)
    config_path = absolute(config_path)
    if not sys.platform.startswith("linux"):
        raise RunnerError("unsupported_platform", 1)
    staged_config = _deployment_path(config_path.as_posix())
    installed_config = staged_config if installed_config is None else _deployment_path(str(installed_config))
    files, warnings = deployment_files(cfg, installed_config)
    output = absolute(output)
    _require(output != output.parent and not any(_within(output.as_posix(), root) for root in SYSTEM_DIRS),
             "invalid_path")
    with directory(output.parent) as parent:
        info = os.fstat(parent)
        _require(info.st_uid == os.geteuid() and not info.st_mode & 0o022, "invalid_path")
        os.mkdir(output.name, mode=0o700, dir_fd=parent)
        bundle = os.open(output.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        try:
            manifest = _write_bundle(bundle, files)
        finally:
            os.close(bundle)
    return {"schema_version": 1, "mode": cfg["mode"], "files": manifest, "warnings": warnings}


def _write_bundle(bundle, files):
    subdirs, manifest = {}, []
    try:
        for filename, (content, mode) in sorted(files.items()):
            folders, _, name = filename.rpartition("/")
            parent = bundle
            if folders:
                if folders not in subdirs:
                    os.mkdir(folders, 0o700, dir_fd=bundle)
                    subdirs[folders] = os.open(folders, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=bundle)
                parent = subdirs[folders]
            payload = content.encode()
            with os.fdopen(os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                   mode, dir_fd=parent), "wb") as stream:
                os.fchmod(stream.fileno(), mode)
                stream.write(payload)
            manifest.append({"path": filename, "sha256": hashlib.sha256(payload).hexdigest(), "mode": f"{mode:04o}"})
    finally:
        for fd in subdirs.values():
            os.close(fd)
    return manifest
