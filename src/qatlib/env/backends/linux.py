from __future__ import annotations

import os
from fractions import Fraction
import shutil
import signal
import subprocess
import sys
from pathlib import Path


def systemd_available(env=None) -> bool:
    effective = os.environ if env is None else env
    if not (shutil.which("systemd-run", path=effective.get("PATH")) and os.name == "posix"
            and effective.get("XDG_RUNTIME_DIR")):
        return False
    controllers = Path("/sys/fs/cgroup/cgroup.controllers")
    try:
        if not {"cpu", "memory"}.issubset(controllers.read_text(encoding="ascii").split()):
            return False
        # A controller can be present at the hierarchy root and unavailable
        # to the per-user manager. Inspect the probe's actual kernel limits.
        verify = """
from pathlib import Path

membership = Path('/proc/self/cgroup').read_text().strip().removeprefix('0::')
assert membership.startswith('/') and '..' not in Path(membership).parts
scope = Path('/sys/fs/cgroup') / membership.lstrip('/')
assert int((scope / 'memory.max').read_text()) == 256 * 1024**2
assert int((scope / 'memory.swap.max').read_text()) == 0
quota, period = (scope / 'cpu.max').read_text().split()
assert int(quota) == int(period)
"""
        probe = subprocess.run(
            ["systemd-run", "--user", "--scope", "--quiet", "--slice=qatlib-lean.slice",
             "-p", "MemoryMax=256M", "-p", "MemorySwapMax=0", "-p", "CPUQuota=100%",
             "--", sys.executable, "-I", "-c", verify],
            env=effective, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3,
        )
        return probe.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def enclosing_cgroup_limits(*, memory_mib: int, cpu: int,
                           check_headroom: bool = True,
                           proc_root: Path = Path("/proc"),
                           cgroup_root: Path = Path("/sys/fs/cgroup")) -> dict | None:
    """Recognize existing v2 hard caps, checking every ancestor's headroom.

    No CI environment variable grants this capability. The kernel membership
    and actual controller files must prove both finite memory and CPU limits.
    Soft memory.high thresholds and affinity alone are not hard controllers.
    """
    try:
        memberships = (proc_root / "self/cgroup").read_text().splitlines()
        paths = [line[3:] for line in memberships if line.startswith("0::")]
        if len(paths) != 1 or not paths[0].startswith("/") or ".." in Path(paths[0]).parts:
            return None
        root = cgroup_root.resolve(strict=True)
        current = (root / paths[0].lstrip("/")).resolve(strict=True)
        if not current.is_relative_to(root) or not current.is_dir():
            return None
        memory_limits, headrooms, cpu_limits = [], [], []
        directory = current
        while True:
            memory_file = directory / "memory.max"
            if memory_file.is_file():
                raw = memory_file.read_text().strip()
                if raw != "max":
                    if not raw.isdigit() or int(raw) <= 0:
                        return None
                    used = (directory / "memory.current").read_text().strip()
                    if not used.isdigit():
                        return None
                    memory_limits.append(int(raw))
                    headrooms.append(max(0, int(raw) - int(used)))
            cpu_file = directory / "cpu.max"
            if cpu_file.is_file():
                quota, period = cpu_file.read_text().split()
                if not period.isdigit() or int(period) <= 0:
                    return None
                if quota != "max":
                    if not quota.isdigit() or int(quota) <= 0:
                        return None
                    cpu_limits.append(Fraction(int(quota), int(period)))
            if directory == root:
                break
            directory = directory.parent
    except (OSError, ValueError):
        return None
    if not memory_limits or not cpu_limits:
        return None
    memory_max, memory_remaining, cpu_quota = min(memory_limits), min(headrooms), min(cpu_limits)
    requested_memory = max(2048, int(memory_mib)) * 1024**2
    if requested_memory > memory_max or (check_headroom and requested_memory > memory_remaining):
        raise ValueError(f"enclosing cgroup memory limit/headroom exceeded: requested={requested_memory} "
                         f"limit={memory_max} remaining={memory_remaining}")
    if max(1, int(cpu)) > cpu_quota:
        raise ValueError(f"enclosing cgroup CPU quota exceeded: requested={cpu} limit={float(cpu_quota)}")
    return {"kind": "enclosing_cgroup_v2", "path": str(current), "memory_max": memory_max,
            "memory_remaining": memory_remaining, "cpu_quota": float(cpu_quota)}


def linux_command(command: list[str], *, memory_mib: int, cpu: int, unit: str = "qatlib-build",
                  runtime_sec: float | None = None, scope_available: bool | None = None,
                  slice_name: str = "qatlib-lean.slice") -> list[str]:
    if not (systemd_available() if scope_available is None else scope_available):
        if runtime_sec is not None:
            raise ValueError("bounded execution requires a systemd user CPU/memory scope; no unbounded fallback")
        return list(command)
    memory_mib = max(2048, int(memory_mib))
    quota = max(1, int(cpu)) * 100
    runtime = []
    if runtime_sec is not None:
        # systemd parses decimal durations, with microsecond resolution.
        seconds, usec = divmod(_runtime_usec(runtime_sec), 1_000_000)
        fraction = f"{usec:06d}".rstrip("0") or "0"
        runtime = ["-p", f"RuntimeMaxSec={seconds}.{fraction}", "-p", "KillMode=control-group"]
    return ["systemd-run", "--user", "--scope", f"--unit={unit}", f"--slice={slice_name}",
            "-p", f"MemoryHigh={memory_mib}M", "-p", f"MemoryMax={memory_mib}M",
            "-p", "MemorySwapMax=0", "-p", f"CPUQuota={quota}%", *runtime, "--", *command]


def _runtime_usec(seconds):
    if not 0 < seconds < (2**64 - 1) / 1_000_000:
        raise ValueError("duration cannot be represented as a finite systemd scope limit")
    return max(1, round(seconds * 1_000_000))


def _cgroup_path():
    memberships = Path("/proc/self/cgroup").read_text().splitlines()
    paths = [Path(line[3:]) for line in memberships if line.startswith("0::/")]
    if len(paths) != 1 or ".." in paths[0].parts:
        raise ValueError("cannot determine cgroup v2 membership")
    return Path("/sys/fs/cgroup") / paths[0].relative_to("/")


def checked_scope(argv, env, *, memory_mib, cpu, runtime_sec):
    """Set up a user scope whose pre-exec gate verifies the actual kernel limits."""
    import uuid
    from qatlib.env.admission import ResourceControlError
    from qatlib.env.runner_maintenance import ACTIVITY_ENV

    runner = shutil.which("systemd-run", path=env.get("PATH"))
    busctl = shutil.which("busctl", path=env.get("PATH"))
    if not runner or not busctl:
        raise ResourceControlError("qatlib run requires systemd-run and busctl with a delegated user scope")
    try:
        current = _cgroup_path()
        duration = _runtime_usec(runtime_sec)
        slice_name = "qatlib-lean.slice"
        tenant = ""
        if env.get(ACTIVITY_ENV):
            tenant = next((str(path) for path in current.parents if path.name.endswith(".slice")), "")
            if not tenant:
                raise ValueError("cannot identify the Runner's parent slice")
            slice_name = Path(tenant).name
        # Older scope launchers do no variable expansion and lack the flag.
        help_text = subprocess.check_output([runner, "--help"], env=env, timeout=3)
        literal_args = ["--expand-environment=no"] if b"--expand-environment" in help_text else []
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise ResourceControlError(f"cannot set up systemd user scope: {error}") from error

    unit = f"qatlib-run-{os.getpid()}-{uuid.uuid4().hex}.scope"
    gate = [sys.executable, "-I", str(Path(__file__).resolve()), unit, str(current), tenant,
            str(memory_mib * 1024**2), str(cpu), str(duration), str(Path(busctl).absolute()), *argv]
    command = linux_command(gate, memory_mib=memory_mib, cpu=cpu, runtime_sec=runtime_sec,
                            unit=unit, scope_available=True, slice_name=slice_name)
    return [str(Path(runner).absolute()), "--quiet", "--collect", "--no-ask-password", "--description=Qatlib managed command",
            *literal_args, *command[1:]]


def _verify_scope(scope, unit, original, tenant, memory_bytes, cpu):
    if scope.name != unit or scope == original:
        raise ValueError("command did not enter its dedicated cgroup")
    if tenant is not None and tenant not in scope.parents:
        raise ValueError("user scope would leave the Runner's parent slice")
    # A user manager can move a process out of its original service. Refuse
    # if that would remove any enclosing CPU or memory constraints.
    for ancestor in (original, *original.parents):
        if ancestor in scope.parents:
            break
        for name, unlimited in (("memory.max", "max"), ("memory.high", "max"),
                                ("memory.swap.max", "max"), ("cpu.max", "max"), ("cpuset.cpus", ""),
                                ("cpuset.mems", "")):
            try:
                value = (ancestor / name).read_text().split()
            except FileNotFoundError:
                continue
            if (value[0] if value else "") != unlimited:
                raise ValueError(f"user scope would leave an enclosing {name} limit at {ancestor.name}")
    quota, period = (scope / "cpu.max").read_text().split()
    if (int((scope / "memory.max").read_text()) != memory_bytes
            or int((scope / "memory.swap.max").read_text()) != 0
            or int(period) <= 0 or int(quota) != cpu * int(period)):
        raise ValueError("scope CPU, memory or swap hard limit differs from the requested limit")


def _launch(argv):
    unit, original, tenant, memory, cpu, duration, busctl, *command = argv
    scope = _cgroup_path()
    _verify_scope(scope, unit, Path(original), Path(tenant) if tenant else None, int(memory), int(cpu))
    unit_path = "/org/freedesktop/systemd1/unit/" + unit.replace("-", "_2d").replace(".", "_2e")
    properties = subprocess.check_output([busctl, "--user", "get-property", "org.freedesktop.systemd1",
        unit_path, "org.freedesktop.systemd1.Scope", "RuntimeMaxUSec", "KillMode"], timeout=3)
    if properties.splitlines() != [f"t {duration}".encode("ascii"), b's "control-group"']:
        raise ValueError("scope runtime or kill mode differs from the requested limit")
    print(f"RESOURCE_CONTROL Linux systemd user scope: {int(memory) // 1024**2} MiB, {cpu} CPU", file=sys.stderr)
    # Match the signal dispositions that subprocess.Popen restores at exec.
    for signum in (signal.SIGPIPE, signal.SIGXFSZ):
        signal.signal(signum, signal.SIG_DFL)
    os.execvp(command[0], command)


if __name__ == "__main__":
    try:
        _launch(sys.argv[1:])
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"RESOURCE_CONTROL Linux scope could not start the command: {error}", file=sys.stderr)
        raise SystemExit(1)
