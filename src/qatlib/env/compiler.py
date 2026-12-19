"""Apply runtime Lean threads and heavy-module admission without changing depHash.

Lake 4.35 supports LAKE_OVERRIDE_LEAN + LEAN_SYSROOT. A workspace-local overlay
uses the *same* real compiler and githash, with runtime arguments supplied after
Lake has computed its trace. Neither lakefile.toml nor dependency sources change.
"""
from __future__ import annotations

import fnmatch
import hashlib
import os
from pathlib import Path
import sys
import time

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from qatlib.env import supervisor
from qatlib.project.envvars import env_value


def _resource_options(args, threads, memory_mib, *, compact):
    """Apply one managed value per option, preserving the program argument tail."""
    result = []
    i = 0
    while i < len(args) and args[i] not in ("--run", "--"):
        arg = args[i]
        i += 1
        if arg in ("-j", "-M", "--threads", "--memory"):
            if i == len(args) or not args[i].isascii() or not args[i].isdigit():
                raise ValueError(f"{arg} requires a numeric argument")
            i += 1
        elif arg.startswith(("--threads=", "--memory=", "-j", "-M")):
            value = arg.partition("=")[2] if arg.startswith("--") else arg[2:]
            if not value.isascii() or not value.isdigit():
                raise ValueError(f"{arg} requires a numeric argument")
        else:
            result.append(arg)
    if compact:
        return [f"-j{threads}", f"-M{memory_mib}", *result, *args[i:]]
    return [*result, "-j", str(threads), "-M", str(memory_mib), *args[i:]]


def compiler_command(command: list[str] | tuple[str, ...], *, jobs: int = 2,
                     memory_mib: int = 2048) -> list[str]:
    """Normalize resource flags for a direct Lean invocation."""
    return [command[0], *_resource_options(command[1:], max(1, int(jobs)),
                                           max(2048, int(memory_mib)), compact=False)]


def parse_dep_hash(text: str) -> str | None:
    match = __import__("re").search(r"depHash\s*[:=]\s*([0-9a-fA-F]+)", text)
    return match.group(1) if match else None


def _link(destination: Path, target: Path) -> None:
    if destination.is_symlink() and destination.resolve() == target.resolve():
        return
    if destination.exists() or destination.is_symlink():
        raise ValueError(f"runtime overlay path already exists with a different identity: {destination}")
    destination.symlink_to(target, target_is_directory=target.is_dir())


def _lake_workers(env: dict[str, str]) -> int:
    """Let Lake submit more work only when *all* compilers use the slot gate."""
    jobs = max(1, int(env_value(env, "QATLIB_JOBS", "1")))
    extra = int(env_value(env, "QATLIB_LAKE_LOOKAHEAD", "0"))
    if not 0 <= extra <= jobs:
        raise ValueError("lake_lookahead must be between zero and jobs")
    if extra:
        weight = int(env_value(env, "QATLIB_HEAVY_JOB_SLOTS", "1"))
        if not 1 < weight <= jobs or not env_value(env, "QATLIB_HEAVY_PATTERNS", "").strip(", "):
            raise ValueError("lake_lookahead requires weighted compiler admission")
    return jobs + extra


def environment(project: Path, base_env: dict[str, str]) -> dict[str, str]:
    """Create an idempotent toolchain overlay; never change a real toolchain."""
    result = dict(base_env)
    if os.name != "posix":
        raise ValueError("runtime Lean thread/admission overlay currently requires POSIX")
    from qatlib.env.toolchain import resolve_installed_toolchain
    from qatlib.project.git import redirected_directory
    installed = resolve_installed_toolchain(Path(project), result)
    result = installed.environment(result)
    sysroot, real = installed.root, installed.lean
    identity = hashlib.sha256(str(sysroot).encode()).hexdigest()[:16]
    overlay = Path(project).resolve() / ".lake/qatlas-runtime" / identity
    for path in (overlay.parent, overlay, overlay / "bin"):
        if redirected_directory(path):
            raise ValueError(f"shared/symlinked runtime overlay is forbidden: {path}")
    overlay.mkdir(mode=0o700, parents=True, exist_ok=True)
    (overlay / "bin").mkdir(mode=0o700, exist_ok=True)
    for item in sysroot.iterdir():
        if item.name != "bin":
            _link(overlay / item.name, item)
    for item in (sysroot / "bin").iterdir():
        if item.name != "lean":
            _link(overlay / "bin" / item.name, item)
    wrapper = overlay / "bin/lean"
    content = (f"#!{sys.executable}\nimport runpy\n"
               f"runpy.run_path({str(Path(__file__).resolve())!r}, run_name='__main__')\n")
    if wrapper.is_symlink():
        raise ValueError(f"runtime compiler wrapper must not be a symlink: {wrapper}")
    if not wrapper.exists() or wrapper.read_text() != content:
        temporary = wrapper.with_name(f"lean.{os.getpid()}.tmp")
        with temporary.open("x") as stream:
            stream.write(content)
        temporary.chmod(0o700)
        temporary.replace(wrapper)
    bindir = str(overlay / "bin")
    entries = [entry for entry in result["PATH"].split(os.pathsep) if entry != bindir]
    result.update(LAKE_OVERRIDE_LEAN="true", LEAN_SYSROOT=str(overlay), QATLIB_REAL_LEAN=str(real),
                  PATH=os.pathsep.join([bindir, *entries]))
    # Preserve the real prefix in actual compiler calls. Lake still resolves its
    # compiler via the overlay, whose --githash is the real compiler's githash.
    result["QATLIB_REAL_SYSROOT"] = str(sysroot)
    # Lake schedules independent modules on its own worker pool. The Lean
    # wrapper below applies the separate per-compiler thread budget via -j.
    if env_value(result, "QATLIB_JOBS", None):
        result["LEAN_NUM_THREADS"] = str(_lake_workers(result))
    default_lock_dir = str(Path(result.get("LAKE_CACHE_DIR") or overlay) / "qatlas-heavy-slots")
    result["QATLIB_HEAVY_LOCK_DIR"] = env_value(result, "QATLIB_HEAVY_LOCK_DIR", default_lock_dir)
    return result


def _acquire_slot(directory: Path, slots: int) -> int:
    import fcntl

    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink():
        raise ValueError("heavy admission directory must not be a symlink")
    while True:
        for index in range(slots):
            fd = os.open(directory / f"{index}.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                os.set_inheritable(fd, True)
                return fd
            except BlockingIOError:
                os.close(fd)
        time.sleep(0.05)


def _acquire_memory(directory: Path, jobs: int, weight: int) -> None:
    """Take a whole set of memory slots before exec. Process exit releases them."""
    import fcntl

    if not 1 <= weight <= jobs:
        raise ValueError("heavy_job_slots must be between 1 and jobs")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink():
        raise ValueError("memory admission directory must not be a symlink")
    # A single allocator holds the queue while waiting for free slots. Existing
    # compilers do not need this lock to release theirs, even on SIGKILL.
    flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW
    gate = os.open(directory / "admit.lock", flags, 0o600)
    acquired = []
    try:
        fcntl.flock(gate, fcntl.LOCK_EX)
        while True:
            for i in range(jobs):
                fd = os.open(directory / f"{i}.lock", flags, 0o600)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    os.close(fd)
                    continue
                except BaseException:
                    os.close(fd)
                    raise
                acquired.append(fd)
                if len(acquired) == weight:
                    for held in acquired:
                        os.set_inheritable(held, True)
                    return
            # Release partial reservations before waiting, keeping our place.
            for fd in acquired:
                os.close(fd)
            acquired.clear()
            time.sleep(0.05)
    except BaseException:
        for fd in acquired:
            os.close(fd)
        raise
    finally:
        os.close(gate)


def main() -> int:
    args = sys.argv[1:]
    real = env_value(os.environ, "QATLIB_REAL_LEAN")
    sources = [value for value in args if value.endswith(".lean")]
    if sources:
        patterns = [item.strip() for item in env_value(os.environ, "QATLIB_HEAVY_PATTERNS", "").split(",") if item.strip()]
        heavy = any(fnmatch.fnmatch(source, pattern) or pattern in source for source in sources for pattern in patterns)
        if heavy:
            slots = int(env_value(os.environ, "QATLIB_HEAVY_JOBS", "1"))
            if slots < 1:
                raise ValueError("QATLIB_HEAVY_JOBS must be positive")
            _acquire_slot(Path(env_value(os.environ, "QATLIB_HEAVY_LOCK_DIR")), slots)
        threads = int(env_value(os.environ, "QATLIB_LEAN_THREADS", "2"))
        if threads < 1:
            raise ValueError("QATLIB_LEAN_THREADS must be positive")
        from qatlib.project.config import memory_bytes
        total = memory_bytes(env_value(os.environ, "QATLIB_MEMORY_BUDGET", str(4 * 1024**3)))
        processes = max(1, int(env_value(os.environ, "QATLIB_JOBS", "1")))
        memory_mib = max(2048, total // (1024**2) // processes)
        weight = int(env_value(os.environ, "QATLIB_HEAVY_JOB_SLOTS", "1"))
        if not 1 <= weight <= processes:
            raise ValueError("heavy_job_slots must be between 1 and jobs")
        if weight > 1:
            if not patterns or memory_mib * processes * 1024**2 > total:
                raise ValueError("invalid weighted compiler budget or missing heavy patterns")
            required = weight if heavy else 1
            _acquire_memory(Path(env_value(os.environ, "QATLIB_HEAVY_LOCK_DIR")) / "memory",
                            processes, required)
            memory_mib *= required
        args = _resource_options(args, threads, memory_mib, compact=True)
    actual = dict(os.environ)
    if sources:
        actual["LEAN_NUM_THREADS"] = str(threads)
    actual["LEAN_SYSROOT"] = env_value(actual, "QATLIB_REAL_SYSROOT")
    os.execve(real, [real, *args], actual)
    return 1  # unreachable


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, KeyError) as error:
        print(f"Lean runtime admission failed: {error}", file=sys.stderr)
        raise SystemExit(1)
