"""Private Lean workspaces backed by Lake's shared artifact cache (Python 3.11)."""
from __future__ import annotations

import argparse
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
import json
import math
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
import tomllib
import uuid

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from qatlib.env import diagnostics, github_transport, resources, supervisor, toolchain, trash
from qatlib.env import admission
from qatlib.project.envvars import env_value
from qatlib.env.file_lock import locked_file, locked_until
from qatlib.project.git import (linked_primary, local_source, local_url as _local_url, matches_repository,
                                package_candidates, package_mirror, read_environment, redirected_directory, source_roots,
                                source_scope)
from qatlib.project.lake import command_index, manifest

ENV_KEYS = ("ELAN_TOOLCHAIN", "LAKE_CACHE_DIR", "LAKE_ARTIFACT_CACHE",
            "LEAN_NUM_THREADS", "MATHLIB_NO_CACHE_ON_UPDATE")
ARTIFACT = re.compile(r"[0-9a-f]{16}\.[A-Za-z0-9.]+\Z")
GIB = 1024 ** 3
MEMORY_PER_JOB = 4 * GIB


def _is_lake(argv):
    return bool(argv) and Path(argv[0]).stem.casefold() == "lake"


def _uses_toolchain(project, argv):
    executable = Path(argv[0]).stem.casefold() if argv else ""
    return executable in {"lake", "lean", "elan"} or (
        (project / "lean-toolchain").is_file()
        and (executable in {"bash", "sh", "zsh", "cmd", "pwsh", "powershell"}
             or executable.startswith(("python", "pypy"))))


def command_runtime_environment(project, env, argv, *, local_only=False):
    effective = dict(os.environ if env is None else env)
    managed = _uses_toolchain(project, argv) or (local_only and (project / "lean-toolchain").is_file())
    if managed:
        effective = toolchain.resolve_installed_toolchain(project, effective).environment(effective)
    if _is_lake(argv) and not local_only:
        effective = command_environment(project, effective, argv)
    threads = env_value(effective, "QATLIB_LEAN_THREADS", None)
    if threads and (managed or (local_only and sys.platform == "win32")):
        if sys.platform == "win32":
            # The runtime overlay wraps the toolchain in POSIX symlink shims.
            # Native Lake uses LEAN_NUM_THREADS; it has no per-compiler -M or
            # heavy-slot wrapper. Do not silently accept a slot contract that
            # this path cannot enforce. Aggregate caps belong to the runner.
            if env_value(effective, "QATLIB_HEAVY_PATTERNS", "").strip(", \t"):
                raise admission.ResourceControlError("Windows runtime cannot enforce heavy_patterns/heavy_jobs without the POSIX compiler overlay; "
                                 "set heavy_patterns=[] (QATLIB_HEAVY_PATTERNS='') to select aggregate Job Object limits")
            effective["LEAN_NUM_THREADS"] = threads
        else:
            from qatlib.env.compiler import environment as compiler_environment
            effective = compiler_environment(project, effective)
    return effective


def _memory_budget(effective):
    value = env_value(effective, "QATLIB_MEMORY_BUDGET", 4 * GIB)
    try:
        return int(value)
    except ValueError:
        return int(float(value))


@contextmanager
def _pool_scope(effective, *, building, project=None, on_lease_lost=None, check_headroom=False):
    """Admit builds to the machine pool and renew the lease while running."""
    if not building:
        yield None
        return
    from qatlib.locations import pool_paths
    from qatlib.env.pool import Pool, PoolBusyError, PoolCapacityError
    raw_memory = _memory_budget(effective)
    mib = 1024**2
    memory_mib = max(2048, (raw_memory + mib - 1) // mib if raw_memory > 65536 else raw_memory)
    cpu = max(1, int(env_value(effective, "QATLIB_JOBS", "1"))) * max(1, int(env_value(effective, "QATLIB_LEAN_THREADS", effective.get("LEAN_NUM_THREADS", "1"))))
    pool_budget = env_value(effective, "QATLIB_POOL_BUDGET_MIB", None)
    pool_cpu = env_value(effective, "QATLIB_POOL_CPU", None)
    try:
        if pool_budget is None or pool_cpu is None:
            config = resources.resolve_config(project or Path.cwd(), env=effective).configuration
            pool_budget = config.local_pool_mib
            pool_cpu = config.local_pool_cpu
        pool_budget, pool_cpu = int(pool_budget), int(pool_cpu)
    except ValueError as error:
        raise admission.ResourceError(str(error)) from error
    if memory_mib > pool_budget or cpu > pool_cpu:
        raise admission.ResourceError(f"本机池硬上限拒绝准入: request={memory_mib}MiB/{cpu}cpu pool={pool_budget}MiB/{pool_cpu}cpu")
    pool = Pool(budget_mib=pool_budget, budget_cpu=pool_cpu, state_dir=pool_paths(effective)[2])

    def headroom():
        host = resources.probe_resources()
        available = min(host.physical_memory, host.available_memory, host.memory_headroom) // mib
        if cpu > host.effective_cpus:
            raise admission.ResourceError(f"requested {cpu}cpu, host permits {host.effective_cpus}cpu")
        if memory_mib * mib > host.memory_capacity:
            raise admission.ResourceError(f"requested {memory_mib}MiB exceeds host memory capacity")
        if memory_mib > available:
            raise admission.HostMemoryBusy(f"requested {memory_mib}MiB, host has {available}MiB available")

    def acquire():
        if check_headroom:
            headroom()
        try:
            lease = pool.acquire(memory_mib, cpu, owner=str(Path.cwd()))
        except PoolBusyError as error:
            raise admission.ResourceBusy(str(error)) from error
        except (PoolCapacityError, ValueError, OSError) as error:
            raise admission.ResourceError(str(error)) from error
        if check_headroom:
            try:
                headroom()
            except BaseException:
                pool.release(lease)
                raise
        return lease

    try:
        default_wait = float(env_value(effective, "QATLIB_POOL_WAIT_TIMEOUT", "300"))
    except ValueError as error:
        raise admission.ResourceError("QATLIB_POOL_WAIT_TIMEOUT must be a nonnegative finite number") from error
    try:
        deadline = env_value(effective, "QATLIB_STAGE_DEADLINE", None)
        lease = admission.retry(acquire, default=default_wait,
                                deadline=float(deadline) if deadline else None)
    except admission.HostMemoryBusy:
        raise
    except admission.ResourceBusy as error:
        raise admission.AdmissionTimeout(f"local build pool admission timed out: {error}") from error
    stop = threading.Event()
    lost = threading.Event()

    def renew():
        while not stop.wait(max(1.0, pool.ttl / 3)):
            try:
                pool.heartbeat(lease)
            except Exception as error:
                if not stop.is_set():
                    lost.set()
                    print(f"QATLIB_LEASE_LOST {error}", file=sys.stderr, flush=True)
                    if on_lease_lost is not None:
                        on_lease_lost()
                return

    def verify_lease():
        if lost.is_set():
            raise admission.ResourceControlError("local build pool lease was lost during execution")

    heartbeat = threading.Thread(target=renew, name="qatlib-pool-heartbeat", daemon=True)
    try:
        heartbeat.start()
        yield verify_lease
        verify_lease()
    finally:
        failed = sys.exc_info()[0] is not None
        stop.set()
        if heartbeat.ident is not None:
            heartbeat.join(timeout=2)
        try:
            pool.release(lease)
        except (OSError, RuntimeError, ValueError) as error:
            if not failed:
                raise admission.ResourceControlError(f"could not release local pool lease: {error}") from error
            print(f"QATLIB_LEASE_RELEASE_FAILED {error}", file=sys.stderr, flush=True)


def _backend_command(argv, effective, *, building, require_limits=False, allow_local_heavy=False):
    if not building:
        return list(argv)
    scope = env_value(effective, "QATLIB_USE_SYSTEMD_SCOPE", None)
    if scope not in {None, "0", "1"}:
        raise admission.ResourceControlError("QATLIB_USE_SYSTEMD_SCOPE must be 0 or 1")
    if scope == "0" and sys.platform.startswith("linux"):
        if require_limits:
            raise admission.ResourceControlError("heavy local execution requires an enabled hard resource controller")
        print("RESOURCE_CONTROL Linux systemd scope explicitly disabled", file=sys.stderr)
        return list(argv)
    raw_memory = _memory_budget(effective)
    memory_mib = max(2048, raw_memory // (1024 * 1024) if raw_memory > 65536 else raw_memory)
    cpu = max(1, int(env_value(effective, "QATLIB_JOBS", "1"))) * max(1, int(env_value(effective, "QATLIB_LEAN_THREADS", effective.get("LEAN_NUM_THREADS", "1"))))
    if sys.platform.startswith("linux"):
        from qatlib.env.backends.linux import enclosing_cgroup_limits, linux_command, systemd_available
        if not systemd_available(effective):
            try:
                protection = enclosing_cgroup_limits(memory_mib=memory_mib, cpu=cpu, check_headroom=False)
            except ValueError as error:
                raise admission.ResourceControlError(str(error)) from error
            if protection is not None:
                print("RESOURCE_CONTROL " + json.dumps(protection, sort_keys=True), file=sys.stderr)
                return list(argv)
            if scope == "1" or (require_limits and not allow_local_heavy):
                raise admission.ResourceControlError("local execution requires a delegated systemd user CPU/memory scope "
                                                     "or an enclosing cgroup v2 with finite memory and CPU hard limits")
            print("RESOURCE_CONTROL Linux has no verified cgroup v2 CPU/memory hard limits. "
                  "Using the build-pool lease and supervised timeouts. "
                  "Use a delegated Linux runner for hard limits.", file=sys.stderr)
            return list(argv)
        return linux_command(list(argv), memory_mib=memory_mib, cpu=cpu,
                             unit=f"qatlib-lean-build-{os.getpid()}-{uuid.uuid4().hex[:8]}", scope_available=True)
    if sys.platform == "darwin":
        if require_limits:
            raise admission.ResourceError("heavy local execution requires aggregate CPU/memory hard limits unavailable on this backend")
        from qatlib.env.backends.macos import macos_limits
        return macos_limits(list(argv), qos=effective.get("QATLIB_MACOS_QOS", "utility"))
    if require_limits and sys.platform != "win32":
        raise admission.ResourceError("heavy local execution requires a supported hard resource controller")
    return list(argv)


@contextmanager
def _windows_job_scope(effective, *, building):
    """One required Job contract for normal builds and cache bootstrap builds."""
    if not building or sys.platform != "win32":
        yield None, None
        return
    if env_value(effective, "QATLIB_USE_JOB_OBJECT", "1") != "1":
        raise admission.ResourceError("managed execution requires a Windows Job Object; QATLIB_USE_JOB_OBJECT cannot disable it")
    from qatlib.env.backends.windows import JobObject
    try:
        job = JobObject(f"qatlib-lean-build-{os.getpid()}-{uuid.uuid4().hex[:8]}")
    except OSError as error:
        raise admission.ResourceControlError(str(error)) from error
    try:
        raw_memory = _memory_budget(effective)
        memory_bytes = raw_memory if raw_memory > 65536 else raw_memory * 1024 * 1024
        cpu = int(env_value(effective, "QATLIB_JOBS")) * int(env_value(effective, "QATLIB_LEAN_THREADS"))
        try:
            cap = float(env_value(effective, "QATLIB_CPU_PERCENT", "100"))
            if not math.isfinite(cap) or not 0 < cap <= 100:
                raise ValueError("QATLIB_CPU_PERCENT must be greater than 0 and at most 100")
            cpu_percent = min(cap, 100 * cpu / (os.cpu_count() or 1))
            job.configure(memory_bytes=max(2048 * 1024 * 1024, memory_bytes), cpu_percent=cpu_percent)
        except (OSError, ValueError) as error:
            raise admission.ResourceControlError(str(error)) from error

        def attach(child):
            if not job.attach_pid(child.pid):
                raise admission.ResourceControlError("cannot attach child to the required Windows Job Object")

        print("RESOURCE_CONTROL Windows Job Object: aggregate CPU/memory limits; "
              "per-compiler -M and heavy-module slots are unavailable", file=sys.stderr)
        yield attach, job.close
    finally:
        job.close()


_admitted = ContextVar("admitted_execution", default=None)


def _admit(project, env, targets, **options):
    from qatlib.env import budget
    with diagnostics.measure("cache_check_ms"):
        plan = budget.admit(project, targets, env=env, defer_headroom=True, **options)
    print("LOCAL_ADMISSION " + json.dumps(plan, ensure_ascii=False, sort_keys=True), file=sys.stderr)
    return plan


@contextmanager
def admitted_gate(project, env, targets=(), *, policy="auto"):
    plan = _admit(project, env, targets, policy=policy, full_gate=True)
    token = _admitted.set((Path(project).resolve(), plan))
    try:
        yield
    finally:
        _admitted.reset(token)


def _managed_child(argv, *, cwd, env, building, plan=None, **options):
    """Apply the same runtime, lease and controller to build and cache clients."""
    project = Path(cwd)
    base = dict(os.environ if env is None else env)
    if building:
        try:
            base = resources.resolve_config(project, env=base).environment(base)
        except ValueError as error:
            raise admission.ResourceError(str(error)) from error
        if int(base["QATLIB_MEMORY_BUDGET"]) < 2 * GIB:
            raise admission.ResourceError("managed builds require a task memory budget of at least 2048 MiB")
    with diagnostics.measure("lake_config_ms"):
        effective = command_runtime_environment(project, base, argv)
    executable = Path(argv[0]).stem.casefold()
    if executable in {"lean", "lake"}:
        suffix = ".exe" if sys.platform == "win32" else ""
        argv = [str(Path(effective["QATLIB_REAL_SYSROOT"]) / "bin" / (executable + suffix)), *argv[1:]]
        options.update(encoding="utf-8", errors="replace")
    if plan and plan["reasons"] and any(float(env_value(effective, key, default)) <= 0 for key, default in
        (("QATLIB_STAGE_TIMEOUT", "10800"), ("QATLIB_MODULE_TIMEOUT", "1800"))):
        raise admission.ResourceError("heavy local execution requires positive stage and module timeouts")
    if building and Path(argv[0]).stem.casefold() == "lean":
        from qatlib.env.compiler import compiler_command
        argv = compiler_command(argv, jobs=int(effective["QATLIB_LEAN_THREADS"]),
            memory_mib=max(2048, int(effective["QATLIB_MEMORY_BUDGET"]) // 1024**2 // int(effective["QATLIB_JOBS"])))
    command = _backend_command(argv, effective, building=building, require_limits=bool(plan and plan["reasons"]),
                               allow_local_heavy=bool(plan and plan.get("allow_local_heavy")))
    with _windows_job_scope(effective, building=building) as (attach, cleanup), \
            _pool_scope(effective, building=building, project=project, check_headroom=building) as verify_lease, \
            diagnostics.measure("build_ms") if building else nullcontext():
        return supervisor.run(
            command, cwd=cwd, env=effective, text=True,
            timeout=float(env_value(effective, "QATLIB_STAGE_TIMEOUT", "10800")) or None,
            module_timeout=float(env_value(effective, "QATLIB_MODULE_TIMEOUT", "1800")) or None,
            process_callback=attach, cleanup_callback=cleanup, abort=verify_lease, **options)


def run(argv, *, cwd, env=None, capture=False, capture_stderr=False, policy="auto", stderr_only=False,
        reserve_full_budget=False, checkpoint_on_failure=False, save_checkpoint=True):
    """Supervise every command, including Python/shell drivers spawning Lake."""
    if checkpoint_on_failure and not save_checkpoint:
        raise ValueError("checkpoint_on_failure requires save_checkpoint")
    project = Path(cwd)
    if _uses_toolchain(project, argv):
        base = dict(os.environ if env is None else env)
        env = toolchain.resolve_installed_toolchain(project, base).environment(base)
    from qatlib.env import budget
    building, targets, full_gate = budget.command_request(argv, project)
    cache_client = building and budget.mathlib_cache_get(argv, project)
    plan = None
    if building:
        if (gate := _admitted.get()) is not None and gate[0] == project.resolve():
            plan = gate[1]
        elif cache_client and not reserve_full_budget:
            budget.require_local_permission(policy=policy, full_gate=budget._full_gate.get())
        else:
            plan = _admit(project, env, targets, policy=policy, full_gate=full_gate,
                          cache_only=budget.cache_only_lean(argv, project),
                          reserve_full_budget=reserve_full_budget)
    # In-place retries leave freshness checks to Lake. Skip even the trace scan,
    # without changing the cache directory, admission policy or child outcome.
    build_started_ns = time.time_ns() if save_checkpoint and building and not cache_client else None
    try:
        output = _managed_child(
            argv, cwd=cwd, env=env, building=building, plan=plan, check=True,
            stdout=subprocess.PIPE if capture else diagnostics.command_stdout(),
            stderr=subprocess.PIPE if stderr_only else subprocess.STDOUT if capture and capture_stderr else None,
        ).stdout
        if checkpoint_on_failure:
            build_started_ns = None
        return output
    except subprocess.CalledProcessError as error:
        error.qatlib_command = argv
        raise
    finally:
        if (build_started_ns is not None and (project / "lean-toolchain").is_file()
                and (env is None or env.get("LAKE_CACHE_DIR") != "")):
            from qatlib.env import checkpoint
            try:
                started = time.monotonic()
                if checkpoint.has_new_trace(project, build_started_ns):
                    result = checkpoint.capture(project, os.environ if env is None else env, since_ns=build_started_ns)
                else:
                    result = {"status": "unchanged", "new_modules": 0, "local_only": True}
                print("LOCAL_CHECKPOINT " + json.dumps({**result, "elapsed_s": round(time.monotonic() - started, 3)}),
                      file=sys.stderr)
            except Exception as error:
                # Preserve the build/cancellation exception; never publish here.
                print("LOCAL_CHECKPOINT_FAILED: " + str(error), file=sys.stderr)


def run_bounded(argv, project, env, *, cpu, memory_mib, timeout):
    """Run one task with strict per-invocation limits and no implicit preparation."""
    if (project / "lean-toolchain").is_file():
        env = _lean_environment(project, env, create_cache=True, preserve_url_map=False, require_manifest=False)
    try:
        config = resources.resolve_config(project, {"jobs": cpu, "lean_threads": 1,
            "memory_budget": memory_mib * 1024**2, "stage_timeout": timeout}, env)
    except ValueError as error:
        raise admission.ResourceError(str(error)) from error
    effective = command_runtime_environment(project, config.environment(env), argv, local_only=True)

    is_linux = sys.platform.startswith("linux")
    if not is_linux and sys.platform != "win32":
        raise admission.ResourceControlError("qatlib run requires per-task CPU/memory hard limits unavailable on this platform")
    if is_linux:
        from qatlib.env.backends.linux import checked_scope
        if env_value(effective, "QATLIB_USE_SYSTEMD_SCOPE", "1") != "1" or not effective.get("XDG_RUNTIME_DIR"):
            raise admission.ResourceControlError("qatlib run requires an enabled systemd user scope with CPU/memory controllers")

    with _pool_scope(effective, building=True, project=project, check_headroom=True) as verify_lease, \
            _windows_job_scope(effective, building=True) as (attach, cleanup):
        if is_linux:
            deadline = env_value(effective, "QATLIB_STAGE_DEADLINE", None)
            if deadline is not None:
                remaining = float(deadline) - time.monotonic()
                if not math.isfinite(remaining):
                    raise ValueError("invalid stage deadline")
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(argv, 0)
                timeout = min(timeout, remaining)
            argv = checked_scope(argv, effective, memory_mib=memory_mib, cpu=cpu, runtime_sec=timeout)
        verify_lease()
        return supervisor.run(argv, cwd=project, env=effective, timeout=timeout,
                              process_callback=attach, cleanup_callback=cleanup, abort=verify_lease)


def package_name(project):
    from qatlib.project.lake import lake_config
    return lake_config(project)["name"]


def package_dir(project, names):
    """Resolve a dependency directory from the lockfile before stale paths."""
    lockfile = project / "lake-manifest.json"
    if lockfile.is_file():
        data = json.loads(lockfile.read_text(encoding="utf-8"))
        for package in data.get("packages", []):
            name = package.get("name", "").strip("«»")
            if name in names:
                return project / ".lake/packages" / name
    for name in names:
        candidate = project / ".lake/packages" / name
        if candidate.exists():
            return candidate
    return project / ".lake/packages" / names[0]


def package_roots(project):
    return [project, *(project / ".lake/packages" / p["name"].strip("«»")
                       for p in manifest(project)["packages"])]


def primary_checkout(project):
    return linked_primary(Path(project).resolve()) or project


def agents_local_path(project):
    """Find local preferences, falling back to the primary checkout and home."""
    project = Path(project).resolve()
    local = project / "AGENTS.local.md"
    if local.is_file():
        return local
    if primary := linked_primary(project):
        if (primary / "AGENTS.local.md").is_file():
            return primary / "AGENTS.local.md"
    global_path = Path.home() / ".agents" / "AGENTS.local.md"
    return global_path if global_path.is_file() else None


def candidate_sources(project, source, env):
    return list(source_roots(project, env, source).candidates())


def source_packages(root, name):
    yield from package_candidates(root, name)


def git_head(path):
    result = supervisor.run(["git", "-C", str(path), "rev-parse", "HEAD"],
                            capture_output=True, text=True)
    return result.stdout.strip() if result.returncode == 0 and result.stdout else None


def _git_common_dir(path: Path, env: dict[str, str]):
    result = supervisor.run(["git", "-C", str(path), "rev-parse", "--git-common-dir"],
                            env=env, capture_output=True, text=True)
    if result.returncode:
        return None
    raw = Path(result.stdout.strip())
    return (path / raw if not raw.is_absolute() else raw).resolve()


def _local_origin(path: Path, env: dict[str, str], *, resolve=True, timeout=None):
    result = supervisor.run(["git", "-C", str(path), "config", "--get", "remote.origin.url"],
                            env=env, capture_output=True, text=True, timeout=timeout)
    if result.returncode or not result.stdout.strip():
        return None
    return _local_url(result.stdout.strip(), path, resolve=resolve)


def _git_result(args, *, env, timeout=300, cwd=None, check=False):
    return supervisor.run(["git", *map(str, args)], cwd=cwd, env=env, check=check,
                          capture_output=True, text=True, timeout=timeout)


def _mirror_repo_state(repo: Path, env: dict[str, str], *, deadline=None):
    """Return whether a mirror is a complete clone and its local origin."""
    if not repo.is_dir() or redirected_directory(repo):
        return False, None
    def remaining():
        return 300 if deadline is None else max(0.001, deadline - time.monotonic())

    common = _git_result(["-C", repo, "rev-parse", "--git-common-dir"], env=env, timeout=remaining())
    if common.returncode:
        return False, None
    shallow = _git_result(["-C", repo, "rev-parse", "--is-shallow-repository"], env=env, timeout=remaining())
    if shallow.returncode or shallow.stdout.strip() != "false":
        return False, None
    partial = _git_result(["-C", repo, "config", "--get", "extensions.partialClone"], env=env, timeout=remaining())
    if partial.returncode == 0 and partial.stdout.strip():
        return False, None
    promisor = _git_result(["-C", repo, "config", "--get-regexp",
                            r"^remote\..*\.promisor$"], env=env, timeout=remaining())
    if promisor.returncode == 0 and promisor.stdout.strip():
        return False, None
    return True, _local_origin(repo, env, timeout=remaining() if deadline is not None else None)


def mirror_lock_path(mirror, name):
    return mirror / ".qatlib-locks" / (name.casefold() + ".lock")


def ensure_pkg_mirror(project: Path, env: dict[str, str]) -> None:
    """Refresh locked Git dependencies in the lane's local package mirror.

    Mirror failures are deliberately warnings: Lake can still fetch the package
    directly, which keeps a transient network outage from failing CI.
    """
    env = network_environment(project, env)
    prefix = github_transport.prefix(env)
    raw_mirror = env_value(env, "QATLIB_PKG_MIRROR", "").strip()
    if not raw_mirror:
        return
    project, mirror = Path(project).resolve(), Path(raw_mirror).expanduser().resolve()
    packages = []
    for pkg in manifest(project)["packages"]:
        url, rev = pkg.get("url"), pkg.get("rev")
        if (pkg.get("type", "git") == "git" or url is not None) and url and rev:
            packages.append((pkg["name"].strip("«»"), str(url), str(rev)))
    if not packages:
        return
    try:
        mirror.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        for name, _, rev in packages:
            print(f"Warning: pkg-mirror refresh skipped for {name} ({rev[:12]}): {error}",
                  file=sys.stderr)
        return
    for name, url, rev in packages:
        target = mirror / ".lake" / "packages" / name
        try:
            if usable_git_mirror(target, rev, project, env):
                continue
            local_url = _local_url(url, project)
            if local_url is not None and local_url in {target.resolve(), project.resolve()}:
                continue
            deadline = env_value(env, "QATLIB_STAGE_DEADLINE", None)
            with locked_until(mirror_lock_path(mirror, name), float(deadline) if deadline else None):
                if usable_git_mirror(target, rev, project, env):
                    continue
                if prefix and url in github_transport.PUBLIC_REPOS:
                    # Exact public URLs are fetched by command_environment
                    # only after exhausting verified local sources.
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                net_env = {**env, "GIT_TERMINAL_PROMPT": "0",
                           "GIT_HTTP_LOW_SPEED_LIMIT": "1024",
                           "GIT_HTTP_LOW_SPEED_TIME": "30"}
                if not target.exists():
                    temporary = target.parent / ("." + name + ".clone-" + uuid.uuid4().hex)
                    try:
                        _git_result(["clone", "--quiet", "--no-checkout", url, temporary],
                                    env=net_env, cwd=project, check=True)
                        _git_result(["-C", temporary, "config", "uploadpack.allowFilter", "true"],
                                    env=net_env, check=True)
                        temporary.replace(target)
                    except Exception:
                        if temporary.exists():
                            try:
                                remove_derived(temporary, net_env)
                            except (OSError, trash.TrashError):
                                print(f"Warning: pkg-mirror could not trash the incomplete clone for {name}",
                                      file=sys.stderr)
                        raise
                else:
                    valid, origin = _mirror_repo_state(target, net_env)
                    if not valid or origin in {target.resolve(), project.resolve()}:
                        continue
                    _git_result(["-C", target, "config", "uploadpack.allowFilter", "true"],
                                env=net_env, check=True)
                    fetched = _git_result(["-C", target, "fetch", "--quiet", "origin", rev],
                                          env=net_env, timeout=300)
                    if fetched.returncode:
                        detail = git_diagnostic(fetched.stderr, net_env)
                        if detail:
                            print(f"Warning: pkg-mirror exact fetch failed for {name} ({rev[:12]}): {detail}",
                                  file=sys.stderr)
                        try:
                            _git_result(["-C", target, "fetch", "--quiet", "--tags", "--prune", "origin"],
                                        env=net_env, check=True)
                        except subprocess.CalledProcessError as error:
                            error.stderr = (fetched.stderr or "") + "\n" + (error.stderr or "")
                            raise
        except (OSError, subprocess.SubprocessError) as error:
            detail = git_diagnostic(getattr(error, "stderr", None), env) or type(error).__name__
            print(f"Warning: pkg-mirror refresh skipped for {name} ({rev[:12]}): {detail}",
                  file=sys.stderr)


def git_diagnostic(stderr, env) -> str:
    detail = stderr.decode("utf-8", "replace") if isinstance(stderr, bytes) else (stderr or "")
    for key, value in env.items():
        if value and (re.search("TOKEN|PASSWORD|SECRET|CREDENTIAL|AUTH", key, re.I)
                      or key.startswith("GIT_CONFIG_VALUE_")):
            detail = detail.replace(value, "[redacted]")
    detail = re.sub(r"(https?://)[^\s/@]+@", r"\1[redacted]@", detail)
    return detail.strip()[-1800:]


def maintain_mirror(mirror: Path, env: dict[str, str], *, gc_cache=False, project=None):
    """Refresh mirrors, prewarm locked Lean toolchains, then optionally GC cache."""
    mirror = Path(mirror).expanduser().resolve()
    packages_dir = mirror / ".lake" / "packages"
    mirror.mkdir(parents=True, exist_ok=True)
    with locked_file(mirror / ".lock"):
        if packages_dir.is_dir():
            for repo in sorted(packages_dir.iterdir()):
                if repo.name.startswith("."):
                    continue  # Ignore unpublished online mirror clones.
                if repo.is_symlink():
                    print(f"Warning: pkg-mirror maintenance skipped symlink {repo}", file=sys.stderr)
                    continue
                try:
                    with locked_file(mirror_lock_path(mirror, repo.name)):
                        valid, origin = _mirror_repo_state(repo, {**env, "GIT_NO_LAZY_FETCH": "1"})
                        if not valid or origin == repo.resolve():
                            print(f"Warning: pkg-mirror maintenance skipped incomplete/self-origin repo {repo}",
                                  file=sys.stderr)
                            continue
                        _git_result(["-C", repo, "config", "uploadpack.allowFilter", "true"],
                                    env=env, check=True)
                        _git_result(["-C", repo, "fetch", "--quiet", "--tags", "--prune", "origin"],
                                    env={**env, "GIT_TERMINAL_PROMPT": "0",
                                         "GIT_HTTP_LOW_SPEED_LIMIT": "1024",
                                         "GIT_HTTP_LOW_SPEED_TIME": "30"}, check=True)
                except (OSError, subprocess.SubprocessError) as error:
                    print(f"Warning: pkg-mirror maintenance failed for {repo.name}: {error}",
                          file=sys.stderr)
    prewarm_toolchains(mirror, env)
    if gc_cache and env.get("LAKE_CACHE_DIR"):
        _maintain_gc(Path(env["LAKE_CACHE_DIR"]), project or mirror, env)


def prewarm_toolchains(mirror: Path, env: dict[str, str]) -> None:
    """Install toolchains named by mirror/runner workspaces before CI needs them."""
    elan_home = Path(env.get("ELAN_HOME") or Path(env.get("HOME", str(Path.home()))) / ".elan")
    elan = elan_home / "bin" / "elan"
    if not elan.is_file():
        print(f"Warning: elan not installed; toolchain prewarm skipped under {mirror}", file=sys.stderr)
        return
    roots = [Path(mirror).expanduser().resolve(), Path(mirror).expanduser().resolve().parent]
    toolchains: set[str] = set()
    for root in roots:
        if not root.is_dir():
            continue
        try:
            candidates = root.rglob("lean-toolchain")
        except OSError:
            continue
        for path in candidates:
            if any(part in {".git", ".lake", "node_modules"} for part in path.parts):
                continue
            try:
                value = path.read_text(encoding="utf-8").strip()
            except OSError:
                continue
            if value:
                toolchains.add(value)
    toolchains.add(env_value(env, "QATLIB_DEFAULT_TOOLCHAIN", "leanprover/lean4:v4.35.0"))
    child_env = {**env, "ELAN_HOME": str(elan_home), "PATH": str(elan.parent) + os.pathsep + env.get("PATH", "")}
    for toolchain in sorted(toolchains):
        try:
            supervisor.run([str(elan), "toolchain", "install", toolchain], cwd=mirror,
                           env=child_env, check=True, stdout=subprocess.DEVNULL)
        except (OSError, subprocess.CalledProcessError) as error:
            print(f"Warning: toolchain prewarm failed for {toolchain}: {error}", file=sys.stderr)


def _maintain_gc(cache: Path, project: Path, env: dict[str, str]):
    if not hasattr(os, "getuid") or not shutil.which("pgrep"):
        print("Warning: automatic cache GC requires local Lake and Lean process detection", file=sys.stderr)
        return
    try:
        with locked_file(cache / ".fetch.lock", blocking=False):
            uid = str(os.getuid())
            running = any(supervisor.run(["pgrep", "-u", uid, "-x", name],
                                         stdout=subprocess.DEVNULL,
                                         stderr=subprocess.DEVNULL).returncode == 0
                          for name in ("lake", "lean"))
            if running:
                print("Warning: cache GC skipped because lake/lean is running", file=sys.stderr)
                return
            if cache.stat().st_dev != project.stat().st_dev:
                return
            _gc_unlocked(cache, workspace=project, apply=True,
                         age=float(env_value(env, "QATLIB_GC_AGE", 14 * 86400)), scope="*",
                         checkpoint_env=env)
    except BlockingIOError:
        print("Warning: cache GC skipped because the lane is busy", file=sys.stderr)


def usable_git_mirror(candidate: Path, rev: str, project: Path, env: dict[str, str]) -> bool:
    """Validate a complete local Git mirror before exposing it to Lake.

    Non-update Lake commands run ``Workspace.materializeDeps`` and
    ``PackageEntry.materialize``, honoring ``LAKE_PKG_URL_MAP`` without
    rewriting ``lake-manifest.json``.  ``lake update`` runs
    ``Workspace.updateAndMaterialize`` and rewrites that manifest, so
    ``command_environment`` strips the map on update/upgrade and never exports
    it to interactive shells.

    Lake fetches with ``--filter=tree:0``.  Local ``git-upload-pack`` runs
    with ``GIT_NO_LAZY_FETCH=1``; shallow, promisor, partial, and
    self-referential mirrors therefore fail or recursively spawn upload-pack.
    Only a complete, non-shallow clone with an independent origin is usable.
    """
    candidate, project = Path(candidate), Path(project)
    local_env = read_environment(env)
    if not candidate.is_dir() or redirected_directory(candidate):
        return False
    try:
        if candidate.resolve() == project.resolve():
            return False
    except OSError:
        return False
    candidate_common = _git_common_dir(candidate, local_env)
    project_common = _git_common_dir(project, local_env)
    if candidate_common is None or candidate_common == project_common:
        return False
    origin = _local_origin(candidate, local_env)
    if origin is not None and origin in {candidate.resolve(), project.resolve()}:
        return False
    shallow = supervisor.run(["git", "-C", str(candidate), "rev-parse", "--is-shallow-repository"],
                             env=local_env, capture_output=True, text=True)
    if shallow.returncode != 0 or shallow.stdout.strip() != "false":
        return False
    partial = supervisor.run(["git", "-C", str(candidate), "config", "--get", "extensions.partialClone"],
                             env=local_env, capture_output=True, text=True)
    if partial.returncode == 0 and partial.stdout.strip():
        return False
    promisor = supervisor.run(["git", "-C", str(candidate), "config", "--get-regexp",
                               r"^remote\..*\.promisor$"], env=local_env,
                              capture_output=True, text=True)
    if promisor.returncode == 0 and promisor.stdout.strip():
        return False
    commit = supervisor.run(["git", "-C", str(candidate), "cat-file", "-e", rev + "^{commit}"],
                            env=local_env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if commit.returncode:
        return False
    objects = supervisor.run(["git", "-C", str(candidate), "rev-list", "--objects", "--no-walk",
                              "--missing=print", rev], env=local_env, capture_output=True, text=True)
    return objects.returncode == 0 and not any(line.startswith("?") for line in objects.stdout.splitlines())


def official_cache(env):
    home = Path(env.get("USERPROFILE" if os.name == "nt" else "HOME", str(Path.home())))
    elan = Path(env.get("ELAN_HOME", str(home / ".elan")))
    lake = shutil.which("lake", path=env.get("PATH", ""))
    shim = lake and Path(lake).parent.resolve() == (elan / "bin").resolve()
    if env.get("ELAN", "elan").strip() and (env.get("ELAN_HOME") or shim):
        tc = env["ELAN_TOOLCHAIN"].replace("/", "--").replace(":", "---")
        return elan / "toolchains" / tc / "lake/cache"
    return Path(env.get("XDG_CACHE_HOME", str(home / ".cache"))) / "lake"


def available_memory_bytes() -> int | None:
    """Return the resource probe's available memory for compatibility callers."""
    try:
        return int(resources.probe_resources().available_memory)
    except (AttributeError, OSError, TypeError, ValueError):
        return None


def default_jobs():
    return resources.resolve_config(Path.cwd()).values["jobs"]


def cache_lock(cache_dir: Path):
    """Exclusive maintenance lock, also shared by legacy cache writers."""
    return locked_file(Path(cache_dir) / ".fetch.lock")


def host_capability():
    if sys.platform == "win32":
        return "windows-job-object"
    if sys.platform == "linux":
        return "linux-cgroup-v2" if Path("/sys/fs/cgroup/cgroup.controllers").is_file() else "linux-supervised"
    return "posix-supervised"


def cache_directory(project, env):
    if env.get("LAKE_CACHE_DIR") == "":
        return None
    if env.get("LAKE_CACHE_DIR"):
        return (project / Path(env["LAKE_CACHE_DIR"]).expanduser()).resolve()
    env = {**env, "ELAN_TOOLCHAIN": (project / "lean-toolchain").read_text().strip()}
    return official_cache(env)


def explain_paths(project, env):
    from qatlib.locations import cloud_state_path, config_paths, index_paths, pool_paths, qatlib_home, secrets_path
    index, legacy_index = index_paths(project, env)
    canonical_pool, legacy_pool, pool = pool_paths(env)
    cache = cache_directory(project, env) if env.get("LAKE_CACHE_DIR") or (project / "lean-toolchain").is_file() else None
    return {
        "qatlib_home": str(qatlib_home(env)),
        "user_config_layers": [str(path) for path in config_paths(env)],
        "r2_key_file": str(secrets_path(env)),
        "pool": {"directory": str(pool), "canonical": str(canonical_pool), "compatibility": str(legacy_pool)},
        "retrieve": {"write": str(index), "read": str(legacy_index if not index.exists() and legacy_index.is_file() else index),
                     "legacy": str(legacy_index)},
        "cloud_state": str(cloud_state_path(project, env)),
        "lake_cache": str(cache) if cache is not None else None,
        "checkpoints": str(cache / "checkpoints") if cache is not None else None,
    }


def dependency_url_map(project, source=None, env=None):
    env = dict(os.environ if env is None else env)
    with source_scope(project, env, source) as roots:
        return _dependency_url_map(roots.project, env, roots)


def _dependency_url_map(project, env, roots):
    try:
        urls = json.loads(env.get("LAKE_PKG_URL_MAP", "{}"))
    except json.JSONDecodeError as error:
        raise ValueError("LAKE_PKG_URL_MAP must contain a JSON object") from error
    if not isinstance(urls, dict):
        raise ValueError("LAKE_PKG_URL_MAP must contain a JSON object")
    if not all(isinstance(value, str) and value for value in urls.values()):
        raise ValueError("LAKE_PKG_URL_MAP entries must be nonempty strings")
    from qatlib.project.config import load_config
    from qatlib.project.inheritance import group
    config = load_config(project, env)
    mapped = {key.strip("«»") for key in urls}
    for pkg in manifest(project)["packages"]:
        if pkg.get("type", "git") != "git" or "rev" not in pkg:
            continue
        name = pkg["name"].strip("«»")
        target = project / ".lake/packages" / name
        if name in mapped:
            continue
        candidates = []
        if git_head(target) == pkg["rev"]:
            if origin := _local_origin(target, read_environment(env), resolve=False):
                candidates.append(origin)
        if hint := group(config.exports, "packages", name).get("mirror"):
            if candidate := local_source(hint, project, resolve=False):
                candidates.append(candidate)
        for root in roots.candidates():
            candidates.extend(package_candidates(root, name))
        if candidate := local_source(pkg.get("url"), project, resolve=False):
            candidates.append(candidate)
        for candidate in dict.fromkeys(candidates):
            if (matches_repository(candidate, project, pkg, env=env, deadline=roots.deadline)
                    and usable_git_mirror(candidate, pkg["rev"], project, env)):
                urls[pkg["name"]] = str(candidate)
                break
    return urls


def lake_update_command(argv):
    """Recognize Lake globals without mistaking their values for subcommands.

    --update forces dependency updates for any command. A literal -- terminates
    global options; options after the subcommand belong to that command.
    """
    if not argv or Path(argv[0]).stem != "lake":
        return False
    if any(arg == "--update" or arg.startswith("--update=") for arg in argv[1:]):
        return True
    takes_value = {"-d", "--dir", "-f", "--file", "--packages", "--config", "--toolchain", "--log-level", "--fail-level"}
    i = 1
    while i < len(argv):
        arg = argv[i]
        if arg == "--update" or arg.startswith("--update="):
            return True
        if arg == "--":
            return i + 1 < len(argv) and argv[i + 1] in {"update", "upgrade"}
        if arg in takes_value or arg == "-K":
            i += 2
            continue
        if arg.startswith("-") or arg.startswith("+"):
            i += 1
            continue
        return arg in {"update", "upgrade"}
    return False


def network_environment(project, env):
    """Select the local mirror and validate the optional public Git prefix."""
    effective = dict(env)
    github_transport.prefix(effective)
    configured_mirror = package_mirror(effective)
    if configured_mirror is not None:
        effective["QATLIB_PKG_MIRROR"] = configured_mirror
    return effective


def command_environment(project, env, argv, source=None):
    # Non-update Lake commands materialize locked deps from LAKE_PKG_URL_MAP
    # without rewriting lake-manifest.json.  lake update/upgrade rewrites that
    # file, so keep the map out of those commands and out of interactive envs.
    effective = network_environment(project, env)
    if lake_update_command(argv):
        effective.pop("LAKE_PKG_URL_MAP", None)
    elif (project / "lake-manifest.json").is_file():
        urls = dependency_url_map(project, source, effective)
        mirror = github_transport.prefix(effective)
        if mirror:
            mapped = {key.strip("«»") for key in urls}
            for pkg in manifest(project)["packages"]:
                name = pkg["name"].strip("«»")
                url = pkg.get("url")
                rev = pkg.get("rev")
                if (pkg.get("type") == "git" and url in github_transport.PUBLIC_REPOS
                        and name not in mapped and git_head(project / ".lake/packages" / name) != rev):
                    urls[pkg["name"]] = str(github_transport.cached_repo(project, url, rev, mirror, effective, name=name))
        if urls:
            effective["LAKE_PKG_URL_MAP"] = json.dumps(urls)
    return effective


def environment(project, source=None, base_env=None, cli=None, *, create_cache=True, preserve_url_map=False):
    base = os.environ if base_env is None else base_env
    with source_scope(project, base, source) as roots:
        return _environment(roots.project, base, cli, create_cache=create_cache, preserve_url_map=preserve_url_map)


def _environment(project, base_env, cli, *, create_cache, preserve_url_map):
    env = _lean_environment(project, base_env, create_cache=create_cache, preserve_url_map=preserve_url_map)
    try:
        config = resources.resolve_config(project, cli, env)
    except ValueError as error:
        raise admission.ResourceError(str(error)) from error
    env = config.environment(env)
    if config.values["stage_timeout"] and env_value(env, "QATLIB_STAGE_DEADLINE", None) is None:
        env["QATLIB_STAGE_DEADLINE"] = str(time.monotonic() + config.values["stage_timeout"])
    for warning in config.warnings:
        print("RESOURCE_WARNING: " + warning, file=sys.stderr)
    return env


def _lean_environment(project, base_env, *, create_cache, preserve_url_map, require_manifest=True):
    from qatlib.env.r2_cache import package_environment
    package = package_name(project) if ((project / "lakefile.toml").is_file() or
                                        ((project / "lakefile.lean").is_file() and
                                         (project / "qatlib.toml").is_file())) else ""
    env = network_environment(project, package_environment(package, base_env, project=project if package else None))
    if not preserve_url_map:
        env.pop("LAKE_PKG_URL_MAP", None)
    tc = toolchain.locked_toolchain(project)
    if env.get("ELAN_TOOLCHAIN", tc) != tc:
        toolchain.resolve_installed_toolchain(project, env)
    env["ELAN_TOOLCHAIN"] = tc
    if (project / ".lake/package-overrides.json").exists():
        raise admission.CacheError("package overrides can replace locked dependency pins")
    roots = package_roots(project) if require_manifest or (project / "lake-manifest.json").exists() else [project]
    for root in roots:
        for path in [root, root / ".lake", root / ".lake/build", root / ".lake/packages",
                     root / ".lake/qatlas-tmp", root / ".lake/qatlas-runtime"]:
            if redirected_directory(path):
                raise ValueError(f"shared/symlinked working state is forbidden: {path}")
    cache = cache_directory(project, env)
    if cache is not None and create_cache:
        cache.mkdir(parents=True, exist_ok=True)
    env.update(LAKE_CACHE_DIR=str(cache) if cache is not None else "",
               LAKE_ARTIFACT_CACHE="true" if cache is not None else "false")
    env.setdefault("MATHLIB_NO_CACHE_ON_UPDATE", "1")
    return env


def bootstrap(project, env, source=None):
    from qatlib.env.prepare import prepare
    return prepare(project, env, source=source)


def resolve_dependencies(project, env, source=None):
    """Materialize the existing dependency lock without updating it."""
    # Credentials live only in child environment variables, never ~/.gitconfig.
    env = toolchain.resolve_installed_toolchain(project, env).environment(env)
    env["GIT_TERMINAL_PROMPT"] = "0"
    token = env.get("GITEA_TOKEN", "").strip()
    if token:
        host = env.get("GITEA_HOST", "").strip()
        if not host:
            raise ValueError("GITEA_HOST is required when GITEA_TOKEN is configured")
        if not re.fullmatch(r"[A-Za-z0-9.-]+(?::[0-9]+)?", host):
            raise ValueError("invalid GITEA_HOST")
        import base64
        auth = base64.b64encode(("token:" + token).encode()).decode()
        count = int(env.get("GIT_CONFIG_COUNT", "0"))
        env.update({"GIT_CONFIG_COUNT": str(count + 1),
                    f"GIT_CONFIG_KEY_{count}": f"http.https://{host}/.extraheader",
                    f"GIT_CONFIG_VALUE_{count}": "Authorization: Basic " + auth})
    # resolve-deps materializes the existing lock before executables are built.
    command = ["lake", "resolve-deps"]
    if sys.platform == "win32":
        # Avoid CRLF conversion in new checkouts while treating existing CRLF
        # worktrees as clean. Explicit upstream attributes still apply.
        count = int(env.get("GIT_CONFIG_COUNT", "0"))
        env.update({"GIT_CONFIG_COUNT": str(count + 1),
                    f"GIT_CONFIG_KEY_{count}": "core.autocrlf",
                    f"GIT_CONFIG_VALUE_{count}": "input"})
    ensure_pkg_mirror(project, env)
    locked = (project / "lake-manifest.json")
    before = locked.read_bytes() if locked.is_file() else None
    try:
        run(command, cwd=project, env=command_environment(project, env, command, source), stderr_only=True)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
        detail = git_diagnostic(error.stderr, env)
        if re.search(r"failed to connect|connection timed out|could not resolve host|recv failure|"
                     r"connection reset|TLS|SSL connection timeout", detail, re.I):
            raise admission.CacheTransportError(f"dependency resolution transport failed: {detail}") from error
        if isinstance(error, subprocess.TimeoutExpired):
            raise
        raise admission.CacheError(f"Lake could not resolve locked dependencies (exit {error.returncode})"
                                   + (f": {detail}" if detail else "")) from error
    if before is not None:
        if locked.read_bytes() != before:
            raise ValueError("Lean dependency resolution changed the lock file")
        for pkg in manifest(project)["packages"]:
            if pkg.get("type") == "git" and git_head(project / ".lake/packages" / pkg["name"].strip("«»")) != pkg["rev"]:
                raise ValueError(f"Lean dependency resolution did not check out the locked SHA for {pkg['name']}")


def lake_build_command(argv):
    if not _is_lake(argv):
        return False
    index = command_index(argv)
    return index < len(argv) and argv[index] == "build"


def check(project, env, modules=()):
    """Run the consumer's own import gate, lint, build and kernel audit."""
    from qatlib.env.budget import permission, _permission
    with permission(_permission.get(), full_gate=True), admitted_gate(project, env, modules):
        _check(project, env, modules)


def run_verification(project, env, modules=(), *, executor=None):
    """Run the project's declared verification contract after a build.

    ``lake test`` runs only when the project declares a test driver (legacy
    default) or explicitly enables ``[validation].test``. Declared audits are
    mandatory: a project without either must not present a build as audited.
    Returns ``(test_ran, audit_ran)``.
    """
    from qatlib.env.validation import load_verification
    verification = load_verification(project)
    executor = executor if executor is not None else (lambda command: run(command, cwd=project, env=env))
    test_ran = audit_ran = False
    if verification.runs_test:
        if modules:
            executor(["lake", "exe", "test", *modules])
        else:
            executor(["lake", "test"])
        test_ran = True
    for command in verification.audit_commands(modules):
        executor(command)
        audit_ran = True
    if not test_ran and not audit_ran:
        print("VERIFY_WARNING: project declares no test driver and no audit; "
              "build success is not a kernel audit", file=sys.stderr)
    return test_ran, audit_ran


def _check(project, env, modules):
    """Keep the full-gate scope through every constituent child operation."""
    from qatlib.env.ci import source_imports
    source_imports(project, env)
    run(["lake", "lint"], cwd=project, env=env)
    if modules:
        run(["lake", "build", *modules], cwd=project, env=env)
    else:
        config = tomllib.loads((project / "lakefile.toml").read_text(encoding="utf-8"))
        targets = [lib["name"] for lib in config.get("lean_lib", [])]
        if not targets:
            raise ValueError("lakefile.toml must declare at least one library")
        run(["lake", "build", *targets], cwd=project, env=env)
    run_verification(project, env, modules, executor=lambda command: run(command, cwd=project, env=env))


def atomic_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex)
    temporary.write_text(json.dumps(data, indent=2) + "\n")
    temporary.replace(path)


def remove_derived(path, env_or_os=None):
    """Move a derived file to the operating system Trash."""
    path = Path(path)
    if not path.exists() and not path.is_symlink():
        return
    return trash.trash(path, env_or_os)


def active_lean_processes(project):
    """Best-effort Linux guard; the operator must still ensure the workspace is idle."""
    project, processes = Path(project).resolve(), []
    proc = Path("/proc")
    if proc.is_dir():
        for item in proc.iterdir():
            if not item.name.isdigit():
                continue
            try:
                command = (item / "cmdline").read_bytes().split(b"\0")
                if not command or Path(os.fsdecode(command[0])).stem not in {"lean", "leanir"}:
                    continue
                if (item / "cwd").resolve().is_relative_to(project):
                    processes.append(int(item.name))
            except (OSError, ValueError):
                continue
    return processes


def clean_setup(project, apply=False, include_dependencies=False):
    # --apply is an explicit operator assertion of idleness. /proc catches
    # visible local jobs, but cannot prevent another job starting after the scan.
    if apply:
        if not Path("/proc/self/stat").is_file():
            print("CLEAN_SETUP: local Lean process detection is unavailable without /proc; "
                  "--apply asserts that this worktree is idle.", file=sys.stderr)
        if active_lean_processes(project):
            raise ValueError("clean-setup requires an idle workspace (active lean/leanir)")
    roots = package_roots(project)
    files = []
    for root in roots if include_dependencies else [project]:
        for path in (root, root / ".lake", root / ".lake/build", root / ".lake/build/ir", root / ".lake/qatlas-tmp"):
            if redirected_directory(path):
                raise ValueError("refusing a shared/symlinked build directory")
        files.extend(p for p in (root / ".lake/build/ir").rglob("*.setup.json")
                     if p.is_file() and not p.is_symlink())
    for path in (project / ".lake/qatlas-tmp").glob("*"):
        if not path.is_file() or path.is_symlink() or path.stat().st_size > 64 * 1024 ** 2:
            continue
        try:
            setup = json.loads(path.read_text())
            if isinstance(setup, dict) and {"importArts", "isModule", "name"} <= setup.keys():
                files.append(path)
        except (ValueError, UnicodeError):
            pass
    result = {"files": len(files), "bytes": sum(p.stat().st_size for p in files), "applied": apply}
    if apply:
        for path in files:
            remove_derived(path)
    return result


def descriptors(value):
    if isinstance(value, str) and ARTIFACT.fullmatch(value):
        return {value}
    items = value.values() if isinstance(value, dict) else value if isinstance(value, list) else []
    return set().union(*(descriptors(v) for v in items))


def gc_map_artifacts(saved):
    if not isinstance(saved, dict) or "data" not in saved:
        raise ValueError("unsupported cache output schema")
    data = saved["data"]
    complete = isinstance(data, dict) and isinstance(data.get("i"), str) and bool(data.get("o"))
    return descriptors(data), complete


def _gc_unlocked(cache, *, workspace, apply=False, age=86400, scope=None, checkpoint_env=None):
    from qatlib.env import checkpoint

    result = {"maps": 0, "artifacts": 0, "logical_bytes": 0, "applied": apply,
              "physical_bytes_freed_estimate": 0}
    if age < 0:
        raise ValueError("GC age must be nonnegative")
    if cache.stat().st_dev != workspace.stat().st_dev:
        return {**result, "skipped": "cross-filesystem pool"}
    scope = scope or package_name(workspace)
    cutoff, maps, candidates = time.time() - age, {}, set()
    for path in (cache / "outputs").glob("*/*.json"):
        if any(redirected_directory(p) for p in [path, path.parent, cache / "outputs", cache / "artifacts"]):
            raise ValueError("refusing symlinked cache storage")
        saved = json.loads(path.read_text())
        maps[path], complete = gc_map_artifacts(saved)
        if (scope != "*" and path.parent.name != scope) or not complete or path.stat().st_mtime > cutoff:
            continue
        artifacts = [cache / "artifacts" / name for name in maps[path]]
        if artifacts and all(p.is_file() and not p.is_symlink() and p.stat().st_nlink == 1
                             and p.stat().st_mtime <= cutoff for p in artifacts):
            candidates.add(path)
    retained = set().union(*(arts for p, arts in maps.items() if p not in candidates))
    removable = set().union(*(maps[p] for p in candidates)) - retained
    artifacts = [cache / "artifacts" / name for name in removable]
    stats = [p.stat() for p in artifacts]
    values = os.environ if checkpoint_env is None else checkpoint_env
    checkpoint_age = min(age, int(values.get("QATLIB_CHECKPOINT_MAX_AGE", checkpoint.MAX_AGE)))
    result.update(checkpoint.collect(cache / "checkpoints", values, apply=apply, max_age=checkpoint_age))
    result.update(maps=len(candidates), artifacts=len(artifacts),
                  logical_bytes=sum(s.st_size for s in stats) + result["checkpoint_bytes"])
    if apply:
        for path in [*candidates, *artifacts]:
            remove_derived(path)
        # The Trash backend preserves data until the operator empties it; do
        # not claim those blocks have already been released to the filesystem.
        result["bytes_moved_to_trash_estimate"] = result["checkpoint_trash_bytes"] + sum(
            s.st_blocks * 512 if hasattr(s, "st_blocks") else s.st_size for s in stats)
    return result


def gc(cache, *, workspace, apply=False, age=86400, scope=None):
    cache, workspace = Path(cache), Path(workspace)
    try:
        cache_stat, workspace_stat = cache.stat(), workspace.stat()
    except OSError as error:
        raise ValueError("cache and workspace must be directories") from error
    if hasattr(cache_stat, "st_mode") and not stat.S_ISDIR(cache_stat.st_mode):
        raise ValueError("cache and workspace must be directories")
    if hasattr(workspace_stat, "st_mode") and not stat.S_ISDIR(workspace_stat.st_mode):
        raise ValueError("cache and workspace must be directories")
    if cache_stat.st_dev != workspace_stat.st_dev:
        return {"maps": 0, "artifacts": 0, "logical_bytes": 0, "applied": apply,
                "physical_bytes_freed_estimate": 0, "skipped": "cross-filesystem pool"}
    # Hold the lock across the complete scan and unlink phase.  Lake cache get
    # writes .art.tmp and revision JSONL non-atomically, so GC must not race it.
    with cache_lock(cache):
        return _gc_unlocked(cache, workspace=workspace, apply=apply, age=age, scope=scope)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["workspace"]:
        from qatlib.env.inventory import cli_main as inventory_main
        return inventory_main(argv[1:])
    parser = argparse.ArgumentParser(prog="qatlib-env", description=__doc__)
    parser.add_argument("--project", type=Path, default=Path.cwd())
    parser.add_argument("--source-root", type=Path)
    resource_options = ("jobs", "lean_threads", "memory_budget", "heavy_jobs", "heavy_job_slots", "lake_lookahead", "module_timeout", "stage_timeout", "heavy_patterns",
                        "local_pool_mib", "local_pool_cpu", "max_cold_modules", "max_reverse_modules")
    resource_help = {
        "jobs": "parallel build processes", "lean_threads": "threads per Lean process",
        "memory_budget": "memory per build, in bytes or binary units such as 8GiB",
        "heavy_jobs": "maximum concurrent heavyweight compiler processes",
        "lake_lookahead": "extra Lake workers for queued heavy tasks without increasing compiler slots (POSIX, default 0)",
        "heavy_job_slots": "memory slots per matching Lean process, default 1 (POSIX)",
        "module_timeout": "time limit per Lean module in seconds", "stage_timeout": "total time limit in seconds",
        "heavy_patterns": "comma-separated heavy module patterns",
        "local_pool_mib": "total shared pool memory in MiB", "local_pool_cpu": "total shared pool CPUs",
        "max_cold_modules": "maximum cold modules before a build needs explicit permission",
        "max_reverse_modules": "maximum affected reverse dependencies before a build needs explicit permission",
    }

    def options(target, *, defaults=False):
        github_transport.add_options(target, dest="global_gh_proxy" if defaults else "gh_proxy")
        for name in resource_options:
            target.add_argument("--" + name.replace("_", "-"), default=None if defaults else argparse.SUPPRESS,
                                help=resource_help[name])
        target.add_argument("--offline", action="store_true", default=False if defaults else argparse.SUPPRESS,
                            help="materialize locked dependencies from verified local Git sources without remote caches")
        target.add_argument("--no-prepare", action="store_true", default=False if defaults else argparse.SUPPRESS,
                            help="use already prepared dependencies and artifacts")
        target.add_argument("--allow-local-heavy", action="store_true", default=False if defaults else argparse.SUPPRESS,
                            help="allow a heavy build for this invocation within the hard resource limits")
        admission.add_wait_option(target, default=None if defaults else argparse.SUPPRESS)
        target.add_argument("--full-gate", action="store_true", default=False if defaults else argparse.SUPPRESS)
        target.add_argument("--policy", choices=("auto", "local", "cloud"), default="auto" if defaults else argparse.SUPPRESS)
    options(parser, defaults=True)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("exec", help="bounded Linux experiments/searches; see qatlib-env exec --help")
    from qatlib.env.promotion import add_parser as promotion_parser
    promotion_parser(commands)
    conflicts = commands.add_parser("conflicts", help="check source-level collisions against a locked dependency")
    conflicts.add_argument("--package", required=True)
    conflicts.add_argument("--source", type=Path)
    conflicts.add_argument("--source-root")
    conflicts.add_argument("--upstream-root")
    conflicts.add_argument("--expected-rev", help="explicit source revision for an isolated rehearsal")
    commands.add_parser("workspace", help="read-only multi-root scan and explicit system Trash previews")

    def diagnostics_options(target):
        target.add_argument("--project", type=Path, default=argparse.SUPPRESS)
        target.add_argument("--json", action="store_true", help="include worktree state and phase timings")

    for name in ("env", "shell", "bootstrap", "prepare"):
        target = commands.add_parser(name)
        options(target)
        if name != "shell":
            diagnostics_options(target)
    installer = commands.add_parser("install-toolchain", help="install and verify the locked Lean release")
    installer.add_argument("--project", type=Path, default=argparse.SUPPRESS)
    installer.add_argument("--archive", type=Path, help="local official Lean .zip or .tar.zst")
    installer.add_argument("--sha256", help="trusted official SHA-256 of the archive")
    doctor = commands.add_parser("doctor", help="inspect toolchain, package pins and Lake artifacts without preparing")
    doctor.add_argument("--project", type=Path, default=argparse.SUPPRESS)
    doctor.add_argument("--json", action="store_true", help="emit a machine-readable report")
    from qatlib.env.doctor import CACHE_VERIFICATION_HELP
    doctor.add_argument("--verify-cache", action="store_true", help=CACHE_VERIFICATION_HELP)
    config = commands.add_parser("config", help="explain resource configuration without preparing a workspace",
                                 description="Report host/cgroup capacity, effective settings and user storage paths as JSON. QATLIB_HOME defaults to ~/.qatlib. This does not prepare dependencies or acquire a lease.")
    config.add_argument("action", choices=("explain",))
    config.add_argument("--json", action="store_true", help="emit JSON (the default)")
    options(config)
    cache = commands.add_parser("cache")
    cache.add_argument("action", choices=("explain", "inspect", "upload"))
    cache.add_argument("args", nargs=argparse.REMAINDER)
    from qatlib._manual import manual as handbook
    manual_path, topics = handbook()
    manual = commands.add_parser("docs", help="read the offline manual or topic guides")
    manual.add_argument("topic", nargs="?", choices=topics or None, help="topic name (default: README)")
    manual_mode = manual.add_mutually_exclusive_group()
    manual_mode.add_argument("--path", action="store_true", help="print the selected document path")
    manual_mode.add_argument("--list", action="store_true", help="list available topic names")
    execute = commands.add_parser("run")
    options(execute)
    diagnostics_options(execute)
    execute.add_argument("--reserve-full-budget", action="store_true",
                         help="reserve all slots without estimating cache hits (requires --allow-local-heavy)")
    from qatlib.env import checkpoint
    checkpoint.add_save_options(execute)
    execute.add_argument("args", nargs=argparse.REMAINDER)
    clean = commands.add_parser("clean-setup")
    clean.add_argument("--apply", action="store_true")
    clean.add_argument("--include-dependencies", action="store_true")
    collect = commands.add_parser("gc")
    collect.add_argument("--apply", action="store_true")
    collect.add_argument("--age", type=float, default=86400)
    collect.add_argument("--scope")
    maintain = commands.add_parser("maintain-mirror")
    maintain.add_argument("--mirror", type=Path)
    maintain.add_argument("--gc-cache", action="store_true")
    tree = commands.add_parser("worktree")
    tree.add_argument("path", type=Path)
    tree.add_argument("branch")
    tree.add_argument("--no-bootstrap", action="store_true",
                      help="create a lightweight worktree without restoring Lean caches")
    options(tree)
    validate = commands.add_parser("check")
    options(validate)
    validate.add_argument("--project", type=Path, default=argparse.SUPPRESS)
    validate.add_argument("--server", type=Path, metavar="FILE",
                          help="request single-file diagnostics from the persistent Lean server")
    validate.add_argument("modules", nargs="*")
    pool = commands.add_parser("pool")
    pool.add_argument("action", choices=("status", "prune"), nargs="?", default="status")
    plan = commands.add_parser("plan")
    options(plan)
    plan.add_argument("targets", nargs="*")
    plan.add_argument("--cold", action="store_true")
    plan.add_argument("--memory-mib", type=int, default=0)
    plan.add_argument("--check-remote-cache", action="store_true")
    cloud = commands.add_parser("cloud")
    cloud.add_argument("action", choices=("submit", "status", "logs", "wait", "fetch"))
    cloud.add_argument("--head", default="HEAD")
    cloud.add_argument("--state", type=Path, help="override the per-checkout receipt under QATLIB_HOME/state/cloud (an existing checkout-local receipt is reused)")
    cloud.add_argument("--job-id")
    cloud.add_argument("--bundle", type=Path)
    cloud.add_argument("--destination", type=Path)
    cloud.add_argument("--sha256")
    args = parser.parse_args(argv)
    command_proxy = getattr(args, "gh_proxy", None)
    if command_proxy is not None and args.global_gh_proxy is not None:
        parser.error("specify --gh-proxy or --no-gh-proxy once per invocation")
    args.gh_proxy = args.global_gh_proxy if command_proxy is None else command_proxy
    project = args.project.resolve()
    if args.command == "doctor":
        from qatlib.env.doctor import run
        return run(project, dict(os.environ), source=args.source_root, as_json=args.json,
                   verify_cache=args.verify_cache)
    if args.command == "install-toolchain":
        print(json.dumps(toolchain.install(project, dict(os.environ), archive=args.archive, digest=args.sha256),
                         indent=2))
        return 0
    cli = {name: getattr(args, name, None) for name in resource_options if getattr(args, name, None) is not None}
    if args.command == "check" and args.server is not None:
        if (args.modules or cli or args.offline or args.no_prepare or args.allow_local_heavy
                or args.full_gate or args.policy != "auto" or args.source_root is not None or args.wait_admission is not None):
            parser.error("check --server accepts one file, --project, and GitHub transport options only")
        from qatlib.env.server import main as server_main

        server_args = ["check", "--project", str(project), str(args.server.resolve())]
        if args.gh_proxy == "":
            server_args.append("--no-gh-proxy")
        elif args.gh_proxy is not None:
            server_args.append(f"--gh-proxy={args.gh_proxy}")
        return server_main(server_args)
    if args.command == "conflicts":
        from qatlib.env.conflicts import main as conflicts_main
        selected = ["--package", args.package]
        for key in ("source", "source_root", "upstream_root", "expected_rev"):
            value = getattr(args, key)
            if value is not None:
                selected.extend(["--" + key.replace("_", "-"), str(value)])
        return conflicts_main(selected, project=project)
    if args.command == "promotion":
        from qatlib.env.promotion import cli as promotion_cli
        from qatlib.env.budget import permission
        with permission(args.allow_local_heavy):
            return promotion_cli(project, args, resource_cli=cli)
    if args.command == "docs":
        if args.list:
            if args.topic:
                manual.error("--list cannot pick a topic")
            print("\n".join(topics))
            return 0
        if args.topic:
            if args.topic not in topics:
                manual.error(f"unknown topic: {args.topic}")
            manual_path = topics[args.topic]
        if args.path:
            print(manual_path)
        elif hasattr(sys.stdout, "buffer"):
            sys.stdout.buffer.write(manual_path.read_bytes())
        else:
            sys.stdout.write(manual_path.read_bytes().decode("utf-8"))
        return 0
    if args.command == "config":
        print(json.dumps({**resources.resolve_config(project, cli).explain(),
                          "paths": explain_paths(project, os.environ)}, indent=2))
        return 0
    if args.command in {"pool", "plan", "cloud"}:
        if args.command == "pool":
            from qatlib.env.pool import Pool
            config = resources.resolve_config(project, cli).configuration
            instance = Pool(budget_mib=config.local_pool_mib, budget_cpu=config.local_pool_cpu)
            result = instance.prune() if args.action == "prune" else instance.status()
            print(json.dumps(result, indent=2, sort_keys=True))
            return 0
        if args.command == "plan":
            from qatlib.env.budget import estimate
            result = estimate(project, args.targets, cli=cli, policy=args.policy, cold=args.cold,
                              full_gate=args.full_gate, memory_mib=args.memory_mib,
                              check_remote_cache=args.check_remote_cache)
            print(json.dumps(result, indent=2, ensure_ascii=False, sort_keys=True))
            return 0
        from qatlib.env.cloud import CloudLoop, make_request, unpack_bundle
        if args.action == "fetch" and args.bundle:
            if not args.bundle or not args.destination:
                raise ValueError("cloud fetch requires --bundle and --destination")
            print(json.dumps(unpack_bundle(args.bundle, args.destination, expected_sha256=args.sha256), indent=2))
            return 0
        from qatlib.project.config import load_config
        from qatlib.forge.repo_api import RepoAPI, RepoRef
        config = load_config(project, cli=cli)
        if not config.repository or not config.workflow:
            raise ValueError("cloud mode requires repository and workflow in qatlib-env.toml")
        request = make_request(config, head=args.head, policy="cloud", cold=True)
        ref = RepoRef.parse(config.repository, platform=config.cloud_platform if config.cloud_platform in {"github", "gitea"} else None)
        from qatlib.locations import cloud_state_path
        state_path = args.state or cloud_state_path(project)
        loop = CloudLoop(RepoAPI(ref, token=os.environ.get("GITHUB_TOKEN") or os.environ.get("GITEA_TOKEN")), state_path)
        if args.action == "submit":
            result = loop.submit(request)
        elif args.action == "status":
            result = loop.status()
        elif args.action == "wait":
            result = loop.wait()
        elif args.action == "fetch":
            if not args.destination:
                raise ValueError("cloud fetch requires --destination")
            result = loop.fetch(args.destination)
        else:
            state = json.loads(state_path.read_text(encoding="utf-8"))
            job_id = args.job_id or state.get("job_id")
            if not job_id:
                raise ValueError("cloud logs requires --job-id or a saved job id")
            from qatlib.forge.ci_logs import RangeLogReader, extract_diagnostics
            run_id = state.get("run_id")
            if run_id is None:
                raise ValueError("cloud logs requires a saved run_id")
            reader = RangeLogReader(loop.api.job_log_url(str(run_id), str(job_id)))
            body, headers = reader.read(0, 128 * 1024 - 1)
            result = {"headers": headers, "diagnostics": [d.__dict__ for d in extract_diagnostics(body.decode("utf-8", "replace"))]}
        print(json.dumps(result, indent=2, default=str))
        return 0
    if args.command == "cache" and args.action == "upload":
        from qatlib.env.r2_cache import main as upload
        return upload(["--repo", str(project), *args.args])
    if args.command == "cache" and args.action == "inspect":
        from qatlib.env.r2_cache import inspect_main
        return inspect_main(project, args.args)
    if args.command == "maintain-mirror":
        configured_mirror = env_value(os.environ, "QATLIB_PKG_MIRROR", None)
        mirror = args.mirror or (Path(configured_mirror) if configured_mirror else None)
        if mirror is None:
            raise ValueError("maintain-mirror needs --mirror or QATLIB_PKG_MIRROR")
        maintain_mirror(mirror, dict(os.environ), gc_cache=args.gc_cache, project=project)
        return 0
    with admission.waiting(args.wait_admission), diagnostics.collect(project, enabled=getattr(args, "json", False)) as report:
        return _run_workspace_command(args, project, cli, report)


def _run_workspace_command(args, project, cli, report):
    base_env = None if args.gh_proxy is None else {**os.environ, github_transport.KEY: args.gh_proxy}
    if args.command in {"run", "check"}:
        from qatlib.env import budget
        if args.command == "check":
            active, targets, entire = True, args.modules, True
            needs_prepare = not args.no_prepare
        else:
            requested = args.args[1:] if args.args[:1] == ["--"] else args.args
            active, targets, entire = budget.command_request(requested, project)
            needs_prepare = (active and "--no-build" not in requested and not args.no_prepare
                             and not budget.mathlib_cache_get(requested, project))
        if active:
            budget.require_local_permission(policy=args.policy, full_gate=args.full_gate or entire or getattr(args, "reserve_full_budget", False),
                                            allowed=args.allow_local_heavy)
    with diagnostics.measure("lake_config_ms"):
        if report is not None and args.command == "env":
            env = environment(project, args.source_root, base_env=base_env, cli=cli, create_cache=False)
        else:
            env = environment(project, args.source_root, base_env=base_env, cli=cli)
    if args.command == "env":
        result = {k: env[k] for k in ENV_KEYS}
        if report is not None:
            report["environment"] = result
        else:
            print(json.dumps(result, indent=2))
    elif args.command == "shell":
        for key in ENV_KEYS:
            print(f"export {key}={shlex.quote(env[key])}")
    elif args.command in {"bootstrap", "prepare"}:
        from qatlib.env.prepare import prepare
        from qatlib.env.budget import permission
        with permission(args.allow_local_heavy):
            result = ({"skipped": "explicit --no-prepare"} if args.no_prepare else
                      prepare(project, env, source=args.source_root, offline=args.offline))
        if report is not None:
            report["preparation"] = result
        else:
            print(json.dumps(result, indent=2))
    elif args.command == "cache":
        from qatlib.env import checkpoint
        from qatlib.env.prepare import identity, cold_modules
        print(json.dumps({"toolchain": env["ELAN_TOOLCHAIN"], "identity": identity(project, env),
                          "cold_modules": cold_modules(project, env), "checkpoint": checkpoint.describe(project, env),
                          "resources": resources.resolve_config(project, cli).explain()}, indent=2))
    elif args.command == "check":
        from qatlib.env.budget import permission
        with permission(args.allow_local_heavy, full_gate=True):
            if needs_prepare:
                from qatlib.env.prepare import prepare
                prepare(project, env, source=args.source_root, offline=args.offline, account=False)
            check(project, env, args.modules)
    elif args.command == "run":
        command = args.args[1:] if args.args[:1] == ["--"] else args.args
        if not command:
            raise ValueError("run needs a command after --")
        run_env = {**env, **({"LAKE_PKG_URL_MAP": os.environ["LAKE_PKG_URL_MAP"]}
                             if "LAKE_PKG_URL_MAP" in os.environ else {})}
        # A finished child does not imply an idle workspace: another Lean or
        # leanir process may still consume setup files. Only clean-setup sweeps.
        from qatlib.env.budget import permission
        with permission(args.allow_local_heavy, full_gate=args.full_gate):
            if needs_prepare:
                from qatlib.env.prepare import prepare
                prepare(project, env, source=args.source_root, offline=args.offline, account=False)
            from qatlib.env import checkpoint
            options = checkpoint.save_options(args)
            if args.reserve_full_budget:
                options["reserve_full_budget"] = True
            run(command, cwd=project, env=run_env, policy=args.policy, **options)
    elif args.command == "worktree":
        path = args.path.expanduser().resolve()
        run(["git", "worktree", "add", "-b", args.branch, str(path)], cwd=project)
        visible = agents_local_path(path)
        print("AGENTS.local.md: " + (str(visible) if visible else "repository defaults"), file=sys.stderr)
        if not (args.no_bootstrap or args.no_prepare):
            from qatlib.env.prepare import prepare
            prepare(path, environment(path, project, base_env=base_env, cli=cli), source=project, offline=args.offline)
    elif args.command == "clean-setup":
        print(json.dumps(clean_setup(project, args.apply, args.include_dependencies)))
    elif args.command == "gc":
        print(json.dumps(gc(Path(env["LAKE_CACHE_DIR"]), workspace=project,
                            apply=args.apply, age=args.age, scope=args.scope)))
    return 0


def cli_main(argv=None):
    try:
        return main(argv)
    except toolchain.ToolchainMissing as error:
        return admission.toolchain_failure(error)
    except supervisor.ProcessCancelled as error:
        print("WORKSPACE_CANCELLED: " + str(error), file=sys.stderr)
        admission.report(error.returncode, "cancelled", str(error))
        return error.returncode
    except subprocess.TimeoutExpired as error:
        print("WORKSPACE_TIMEOUT: " + str(error), file=sys.stderr)
        admission.report(124, "timeout", str(error))
        return 124
    except (admission.ResourceError, admission.CacheError) as error:
        print("WORKSPACE_FAILED: " + str(error), file=sys.stderr)
        return admission.failure(error)
    except subprocess.CalledProcessError as error:
        print("WORKSPACE_FAILED: " + str(error), file=sys.stderr)
        return admission.child_failure(error)
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        print("WORKSPACE_FAILED: " + str(error), file=sys.stderr)
        if getattr(error, "qatlib_cache_phase", None):
            return admission.failure(error)
        return 1


if __name__ == "__main__":
    raise SystemExit(cli_main())
