"""Read-only Git identity probes and local repository paths."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import os
from pathlib import Path
import re
import stat
import subprocess
import time
from urllib.parse import unquote, urlparse, urlsplit
from urllib.request import url2pathname

from qatlib.project.envvars import env_value


def read_environment(env):
    clean = {key: value for key, value in env.items() if not key.upper().startswith("GIT_")}
    clean.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                 GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="",
                 GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0")
    return clean


def git(root, *args, env=None, deadline=None):
    command = ["git", "-c", "core.fsmonitor=false", "-C", str(root), *args]
    timeout = 10 if deadline is None else min(10, deadline - time.monotonic())
    if timeout <= 0:
        raise subprocess.TimeoutExpired(command, 0)
    return subprocess.run(command, env=read_environment(os.environ if env is None else env),
                          capture_output=True, timeout=timeout)


def linked_primary(project, env=None, deadline=None):
    """Map a linked worktree's project directory to a verified main checkout."""
    def value(directory, *args):
        result = git(directory, "rev-parse", *args, env=env, deadline=deadline)
        return os.fsdecode(result.stdout.rstrip(b"\r\n")) if result.returncode == 0 else ""

    try:
        top = value(project, "--show-toplevel")
        if not top:
            return None
        top = Path(top)
        marker = top / ".git"
        if not marker.is_file() or redirected_directory(marker):
            return None
        admin = value(project, "--absolute-git-dir")
        common = value(project, "--path-format=absolute", "--git-common-dir")
        if not admin or not common:
            return None
        admin, common = Path(admin), Path(common)
        if (common.name != ".git" or admin.parent != common / "worktrees"
                or any(not path.is_dir() or path.resolve() != path or redirected_directory(path)
                       for path in (admin, admin.parent, common))):
            return None
        backlink = admin / "gitdir"
        if (not backlink.is_file() or redirected_directory(backlink)
                or (admin / Path(os.fsdecode(backlink.read_bytes().rstrip(b"\r\n")))).resolve() != marker):
            return None
        primary = common.parent
        if (value(primary, "--is-bare-repository") != "false"
                or Path(value(primary, "--show-toplevel")) != primary
                or Path(value(primary, "--absolute-git-dir")) != common):
            return None
        mapped = primary / project.relative_to(top)
        if mapped != project and mapped.is_dir() and mapped.resolve() == mapped:
            lakefiles = ("lakefile.toml", "lakefile.lean")
            if (any((project / name).is_file() for name in lakefiles)
                    and not any((mapped / name).is_file() for name in lakefiles)):
                return None
            return mapped
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
        return None
    return None


@dataclass(frozen=True)
class SourceRoots:
    project: Path
    explicit: Path | None
    primary: Path | None
    mirror: Path | None
    deadline: float | None

    def candidates(self):
        return tuple(dict.fromkeys(p for p in (self.mirror, self.explicit, self.primary)
                                   if p is not None and p != self.project))


_active_roots = ContextVar("qatlib_source_roots", default=None)


def package_mirror(env):
    configured = env_value(env, "QATLIB_PKG_MIRROR", None)
    if configured is not None:
        return configured
    try:
        home = Path(env["HOME"]) if env.get("HOME") else Path.home()
    except RuntimeError:
        # Some clients run with a minimal environment and no account home.
        return None
    fallback = home / "pkg-mirror"
    return str(fallback) if fallback.is_dir() else None


def source_roots(project, env, source=None):
    project = Path(project).resolve()
    active = _active_roots.get()
    if active is not None and active.project == project and source is None:
        return active
    hint = source if source is not None else env_value(env, "QATLIB_SOURCE_ROOT", None)
    explicit = local_source(str(hint), project, resolve=False) if hint else None
    raw_deadline = env_value(env, "QATLIB_STAGE_DEADLINE", None)
    deadline = float(raw_deadline) if raw_deadline else None
    return SourceRoots(project, explicit, linked_primary(project, env, deadline),
                       local_source(package_mirror(env), project, resolve=False), deadline)


@contextmanager
def source_scope(project, env, source=None):
    roots = source_roots(project, env, source)
    token = _active_roots.set(roots)
    try:
        yield roots
    finally:
        _active_roots.reset(token)


def package_candidates(root, name):
    return (root / ".lake/packages" / name, root / (name + ".git"), root)


def matches_repository(candidate, project, entry, *, env=None, deadline=None):
    """Confirm the lock's repository identity and exact commit in a local Git store."""
    candidate = Path(candidate)
    if not candidate.is_dir() or candidate.resolve() != candidate.absolute() or redirected_directory(candidate):
        return False
    revision = entry.get("rev")
    if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{40}", revision):
        return False
    expected = repository_identity(entry.get("url"), project)
    if expected is None:
        return False
    admin = candidate / ".git"
    if not admin.is_dir():
        admin = candidate
    if not (admin / "HEAD").is_file():
        return False
    if any(redirected_directory(path) for path in (admin, admin / "objects", admin / "config")):
        return False
    kwargs = {"env": env, "deadline": deadline}
    top = git(candidate, "rev-parse", "--show-toplevel", **kwargs)
    if top.returncode == 0:
        if Path(os.fsdecode(top.stdout.rstrip(b"\r\n"))) != candidate:
            return False
    else:
        git_dir = git(candidate, "rev-parse", "--absolute-git-dir", **kwargs)
        bare = git(candidate, "rev-parse", "--is-bare-repository", **kwargs)
        if git_dir.returncode or Path(os.fsdecode(git_dir.stdout.rstrip(b"\r\n"))) != candidate \
                or bare.returncode or bare.stdout.strip() != b"true":
            return False
    remote = git(candidate, "config", "--local", "--no-includes", "--null", "--get-all", "remote.origin.url",
                 **kwargs)
    if remote.returncode not in (0, 1):
        return False
    origins = remote.stdout.removesuffix(b"\0").split(b"\0") if remote.returncode == 0 else []
    if len(origins) > 1:
        return False
    origin = repository_identity(os.fsdecode(origins[0]), candidate) if origins else None
    if expected not in {origin, ("local", candidate)}:
        return False
    commit = git(candidate, "rev-parse", "--verify", revision + "^{commit}", **kwargs)
    return commit.returncode == 0 and os.fsdecode(commit.stdout.strip()) == revision


def redirected_directory(path):
    if path.is_symlink():
        return True
    try:
        return bool(getattr(path.lstat(), "st_file_attributes", 0) &
                    getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))
    except FileNotFoundError:
        return False


def local_url(value: str, base: Path, *, resolve=True):
    """Resolve a manifest URL only when it names a local filesystem path."""
    if not isinstance(value, str) or not value:
        return None
    if value.startswith("file://"):
        parsed = urlparse(value)
        if parsed.netloc not in ("", "localhost"):
            return None
        path = Path(url2pathname(parsed.path)).expanduser()
    else:
        path = Path(value).expanduser()
        if "://" in value or (":" in value and not path.is_absolute() and not value.startswith(("./", "../"))):
            return None
        path = base / path
    return path.resolve() if resolve else Path(os.path.abspath(path))


def local_source(value, base, *, resolve=True):
    """Keep file URLs on the host filesystem, including Windows drive paths."""
    try:
        if not isinstance(value, str) or not value or any(ord(c) < 32 for c in value):
            return None
        if value.startswith("file://"):
            parsed = urlsplit(value)
            if parsed.query or parsed.fragment or not parsed.path.startswith("/"):
                return None
            # file:////server/share and its percent-encoded forms also name UNC paths.
            value_path = unquote(parsed.path).replace("\\", "/")
            if value_path.startswith("//"):
                return None
        elif value.replace("\\", "/").startswith("//"):
            return None
        return local_url(value, base, resolve=resolve)
    except (OSError, RuntimeError, ValueError):
        return None


def repository_identity(value, base):
    local = local_source(value, base)
    if local is not None:
        return ("local", local)
    if not isinstance(value, str) or any(ord(c) < 32 for c in value):
        return None
    defaults = {"http": 80, "https": 443, "ssh": 22, "git": 9418}
    try:
        parsed = urlsplit(value)
        if parsed.scheme in defaults and parsed.hostname and not (parsed.query or parsed.fragment):
            host, path = parsed.hostname, parsed.path
            port = parsed.port if parsed.port != defaults[parsed.scheme] else None
        elif match := re.fullmatch(r"(?:[^@/:\s]+@)?([\w.-]+):([^:\s]+)", value):
            host, path = match.groups()
            port = None
        else:
            return None
    except ValueError:
        return None
    host, path = host.casefold(), path.strip("/").removesuffix(".git")
    return ("remote", host, port, path.casefold() if host == "github.com" else path) if path else None
