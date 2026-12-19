#!/usr/bin/env python3
"""Run an offline, synthetic Lean 4.35 native cache comparison in a fresh directory."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import platform
import shutil
import struct
import subprocess
import sys
import tarfile
import time

from qatlib.env import incremental_bench, locked_package_pool, resources, toolchain, workspace
from qatlib.env.resource_summary import collect_resource_summary


TOOLCHAIN = "leanprover/lean4:v4.35.0"
MODES = ("private_unpack", "shared_restore", "shared_direct", "locked_pool")
PACKAGE = Path(".lake/packages/dep")
MODULES = 4
DEFINITIONS = 256


def git(project, *args):
    return subprocess.check_output(["git", "-C", str(project), *args], text=True, stderr=subprocess.PIPE,
                                   timeout=30).strip()


def dependency_source(dep: Path) -> str:
    (dep / "Dep").mkdir(parents=True)
    (dep / "lakefile.toml").write_text('name = "dep"\n[[lean_lib]]\nname = "Dep"\n', encoding="utf-8")
    (dep / ".gitignore").write_text(".lake/\n", encoding="utf-8")
    imports = []
    for index in range(MODULES):
        imports.append(f"import Dep.Mod{index}\n")
        (dep / "Dep" / f"Mod{index}.lean").write_text(
            "".join(f"def bench{index}_{number} : Nat := {number}\n" for number in range(DEFINITIONS)), encoding="utf-8")
    (dep / "Dep.lean").write_text("".join(imports), encoding="utf-8")
    git(dep, "init", "-q")
    git(dep, "add", ".")
    git(dep, "-c", "user.name=Benchmark Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "-qm", "Generate benchmark dependency")
    return git(dep, "rev-parse", "HEAD")


def fixture(project, source, revision):
    checkout = project / PACKAGE
    checkout.parent.mkdir(parents=True)
    git(project, "clone", "--no-hardlinks", str(source), str(checkout))
    url = "https://example.invalid/qatlib-benchmark/dep"
    git(checkout, "remote", "set-url", "origin", url)
    (project / "lean-toolchain").write_text(TOOLCHAIN + "\n", encoding="utf-8")
    (project / "lakefile.toml").write_text('name = "app"\ndefaultTargets = ["App"]\n'
                                         f'[[require]]\nname = "dep"\ngit = "{url}"\nrev = "{revision}"\n'
                                         '[[lean_lib]]\nname = "App"\n', encoding="utf-8")
    (project / "lake-manifest.json").write_text(json.dumps({
        "version": "1.2.0", "packagesDir": ".lake/packages", "name": "app", "lakeDir": ".lake",
        "fixedToolchain": False, "packages": [{"type": "git", "name": "dep", "url": url,
            "rev": revision, "inputRev": revision, "configFile": "lakefile.toml", "inherited": False,
            "scope": "", "subDir": None, "manifestFile": "lake-manifest.json"}]}), encoding="utf-8")
    (project / "App.lean").write_text("import Dep\nexample : bench0_0 = 0 := rfl\n", encoding="utf-8")


def lake(lake_bin: Path, project: Path, root: Path, mode: str, *arguments: str) -> str:
    env = {key: value for key, value in os.environ.items() if not key.startswith("LAKE_")}
    native = mode in {"shared_restore", "shared_direct"}
    cache = root / "cache" if native else project / "private-cache"
    env.update(LAKE_CACHE_DIR=str(cache), LAKE_ARTIFACT_CACHE=str(native).lower(),
               LAKE_RESTORE_ARTIFACTS=str(mode == "shared_restore").lower(), LEAN_NUM_THREADS="2")
    proc = subprocess.run([str(lake_bin), "--no-ansi", *arguments], cwd=project, env=env,
                          capture_output=True, text=True, check=False, timeout=60)
    if proc.returncode:
        raise RuntimeError(f"Lake {arguments} failed in {project.name}:\n{proc.stdout}{proc.stderr}")
    return proc.stdout + proc.stderr


def package_pool(lake_bin, project, root):
    settings = locked_package_pool.Settings(root / "pool", "benchmark", False, False, False)
    installed = toolchain.InstalledToolchain(TOOLCHAIN, lake_bin.parent.parent, lake_bin.with_name("lean"), lake_bin)
    env = installed.environment({key: value for key, value in os.environ.items() if not key.startswith("LAKE_")})
    return locked_package_pool.WorktreePool(settings, project, env, [], time.monotonic() + 90, installed)


def phase(name: str, lake_bin: Path, root: Path, mode: str) -> None:
    actual_modes = set()
    for project in sorted(root.glob("tree-*")):
        if name == "restore":
            if mode == "private_unpack":
                # The archive is produced by this script from its own seed.
                with tarfile.open(root / "private-build.tar") as archive:
                    archive.extractall(project / PACKAGE / ".lake", filter="data")
                actual_modes.add("copy")
            elif mode == "locked_pool":
                pool = package_pool(lake_bin, project, root)
                seeded = pool.store.materialize(pool.seed("dep"), deadline=pool.deadline, verify=pool.verify)
                if seeded["status"] != "pool_seed_hit":
                    raise RuntimeError(f"pool materialization did not hit: {seeded}")
                actual_modes.add(seeded["materialization_mode"])
            else:
                actual_modes.add("native_cache")
                print(lake(lake_bin, project, root, mode, "-v", "build", "+Dep"), end="")
                if mode == "shared_restore":
                    local = project / PACKAGE / ".lake/build/lib/lean/Dep.olean"
                    artifacts = root / "cache/artifacts"
                    if not local.is_file() or not any(os.path.samestat(local.stat(), p.stat())
                                                       for p in artifacts.glob("*.olean")):
                        raise RuntimeError("expected a restored OLean sharing a native cache inode")
                else:
                    local = project / PACKAGE / ".lake/build/lib/lean/Dep.olean"
                    output = lake(lake_bin, project, root, mode, "--no-build", "query", "+Dep:olean")
                    if local.exists() or str(root / "cache" / "artifacts") not in output:
                        raise RuntimeError("expected an OLean resolved directly in the native cache")
        elif name == "check":
            print(lake(lake_bin, project, root, mode, "--no-build", "--rehash", "lean", "App.lean"), end="")
        else:
            print(lake(lake_bin, project, root, mode, "build"), end="")
            lake(lake_bin, project, root, mode, "--no-build", "build")
    if name == "restore":
        print("QATLIB_CACHE_RESULT hit")
        for actual in sorted(actual_modes):
            print("QATLIB_REUSE_MODE", actual)


def extent_totals(root, mode):
    """Count distinct physical data extents for retained package outputs on XFS."""
    if not sys.platform.startswith("linux"):
        return None
    import fcntl

    paths = [project / PACKAGE / ".lake/build" for project in root.glob("tree-*")]
    if mode == "locked_pool":
        paths += [root / "pool/entries"]
    elif mode in {"shared_direct", "shared_restore"}:
        paths += [root / "cache/artifacts"]
    extents = {}
    logical = shared = 0
    inodes = set()
    for directory in paths:
        for path in directory.rglob("*"):
            if not path.is_file() or path.is_symlink():
                continue
            name = path.name
            if name == "manifest.json" or name.endswith((".setup.json", ".trace", ".hash")):
                continue
            identity = path.stat()
            logical += identity.st_size
            inode = identity.st_dev, identity.st_ino
            if inode in inodes:
                continue
            inodes.add(inode)
            begin = 0
            with path.open("rb") as stream:
                while True:
                    header = struct.pack("=QQIIII", begin, (1 << 64) - 1 - begin, 1, 0, 256, 0)
                    buf = bytearray(header) + bytearray(256 * 56)
                    try:
                        fcntl.ioctl(stream.fileno(), 0xC020660B, buf, True)  # FS_IOC_FIEMAP
                    except OSError as error:
                        return {"unavailable": str(error)}
                    count = struct.unpack_from("=I", buf, 20)[0]
                    flags = 0
                    for index in range(count):
                        offset, block, size, _, _, flags, *_ = struct.unpack_from("=QQQQQIIII", buf, 32 + index * 56)
                        if flags & 0xE:  # UNKNOWN, DELALLOC, ENCODED
                            return {"unavailable": "non-addressable physical extent"}
                        if not flags & 0x200:  # inline data lives in the inode
                            extents.setdefault(identity.st_dev, set()).add((block, block + size))
                            if flags & 0x2000:  # FIEMAP_EXTENT_SHARED
                                shared += size
                        begin = offset + size
                    if not count or flags & 1:
                        break
    physical = 0
    for spans in extents.values():
        end = 0
        for lo, hi in sorted(spans):
            physical += max(0, hi - max(lo, end))
            end = max(end, hi)
    return {"logical_bytes": logical, "unique_physical_bytes": physical, "shared_extent_bytes": shared,
            "unique_inodes": len(inodes)}


def matrix(lake_bin: Path, root: Path, sizes: list[int], repeats: int) -> dict:
    spec = {"schema_version": 1, "timeout_seconds": 120, "cases": []}
    seeds = {}
    source = root / "dependency-git"
    revision = dependency_source(source)
    for trial in range(1, repeats + 1):
        for count in sizes:
            for mode in MODES:
                name = f"{mode}-{count}-{trial}"
                case_root = root / name
                seed = case_root / "seed"
                fixture(seed, source, revision)
                started = time.perf_counter()
                lake(lake_bin, seed, case_root, mode, "build", "+Dep")
                archive = case_root / "private-build.tar"
                if mode == "private_unpack":
                    with tarfile.open(archive, "w") as stream:
                        stream.add(seed / PACKAGE / ".lake/build", arcname="build")
                publication = None
                if mode == "locked_pool":
                    pool = package_pool(lake_bin, seed, case_root)
                    publication = pool.store.publish(pool.seed("dep"), deadline=pool.deadline, verify=pool.verify)
                seeds[name] = {"seconds": time.perf_counter() - started, "mode": mode,
                               "archive_bytes": archive.stat().st_size if archive.exists() else None,
                               "publication": publication}
                projects = [case_root / f"tree-{i:02d}" for i in range(1, count + 1)]
                for project in projects:
                    fixture(project, source, revision)
                paths = {"worktrees": [str(path) for path in projects]}
                if mode in {"shared_direct", "shared_restore"}:
                    paths["lake_cache"] = str(case_root / "cache")
                script = str(Path(__file__).resolve())
                commands = {key: [sys.executable, script, "--phase", phase_name, str(lake_bin), str(case_root), mode]
                            for key, phase_name in (("cache_restore", "restore"), ("lean_check", "check"),
                                                    ("lake_build", "build"))}
                spec["cases"].append({"name": name, "group": f"{mode}-{count}", "cache": "exact_lock_restore",
                                      "change": "unchanged", "cwd": str(projects[0]), "resource_paths": paths,
                                      "fingerprint_files": ["App.lean", str(PACKAGE / "Dep.lean")], "commands": commands})
    result = incremental_bench.run(spec, base=root)
    for row in result["samples"]:
        row["seed"] = seeds[row["name"]]
        row["artifact_extents"] = extent_totals(root / row["name"], row["seed"]["mode"])
    result["dependency_revision"] = revision
    (root / "matrix.json").write_text(json.dumps(spec, indent=2) + "\n", encoding="utf-8")
    return result


def _version(command):
    return subprocess.check_output(command, text=True, timeout=10).strip()


def doctor_timings(oq: Path, executable: Path, samples: int = 30) -> dict:
    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"}
    command = [str(executable), "doctor", "-C", str(oq), "--json"]
    resolved = resources.resolve_config(oq, env=env)
    cache = workspace.cache_directory(oq, env)
    cli, added = [], []
    statuses = []
    for index in range(samples + 1):
        started = time.perf_counter()
        process = subprocess.run(command, env=env, capture_output=True, check=False, timeout=15)
        elapsed = (time.perf_counter() - started) * 1000
        report = json.loads(process.stdout)
        if not report.get("resource_summary") or process.returncode not in (0, 1):
            raise RuntimeError("OQ doctor did not return its resource summary")
        if index:
            cli.append(elapsed)
            statuses.append({"exit_code": process.returncode, "status": report["status"]})
        for _ in range(10):
            started = time.perf_counter()
            collect_resource_summary(oq, env, cache=cache, resolved=resolved, pool_status=report.get("pool"))
            added.append((time.perf_counter() - started) * 1000)
    return {"oq_head": _version(["git", "-C", str(oq), "rev-parse", "HEAD"]), "cli_samples_ms": cli,
            "cli_ms": incremental_bench._quantiles(cli), "resource_summary_samples_ms": added,
            "resource_summary_ms": incremental_bench._quantiles(added), "statuses": statuses}


def main():
    if sys.argv[1:2] == ["--phase"]:
        _, name, lake_bin, root, mode = sys.argv[1:]
        try:
            phase(name, Path(lake_bin), Path(root), mode)
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            (Path(root) / f"{name}-failure.log").write_text(str(error) + "\n", encoding="utf-8")
            raise
        return 0
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lake", type=Path, required=True)
    parser.add_argument("--work", type=Path, required=True, help="fresh directory for disposable fixtures and logs")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--oq", type=Path, required=True, help="existing read-only doctor target")
    parser.add_argument("--qatlib", type=Path, required=True)
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--sizes", type=int, nargs="+", default=[1, 4, 8])
    args = parser.parse_args()
    if args.repeats < 1 or not args.sizes or min(args.sizes) < 1 or len(set(args.sizes)) != len(args.sizes):
        parser.error("repeats and distinct sizes must be positive")
    args.work.mkdir(parents=True)
    lake_bin = args.lake.resolve()
    version = {"lean": _version([lake_bin.with_name("lean"), "--version"]), "lake": _version([lake_bin, "--version"])}
    if "4.35.0" not in version["lean"] or "4.35.0" not in version["lake"]:
        parser.error("this benchmark requires Lean and Lake 4.35.0")
    report = matrix(lake_bin, args.work.resolve(), args.sizes, args.repeats)
    host = resources.probe_resources()
    filesystem = (_version(["findmnt", "--noheadings", "--output", "FSTYPE", "--target", str(args.work)])
                  if shutil.which("findmnt") else None)
    report["environment"] = {**version, "platform": platform.platform(), "filesystem": filesystem,
                             "logical_cpus": host.cpu_count, "effective_cpus": host.effective_cpus,
                             "physical_memory_bytes": host.physical_memory, "memory_capacity_bytes": host.memory_capacity,
                             "modules": MODULES, "definitions_per_module": DEFINITIONS,
                             "repeats": args.repeats, "sizes": args.sizes}
    report["doctor"] = doctor_timings(args.oq.resolve(), args.qatlib.resolve())
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return int(any(phase["outcome"] not in {"success", "skipped"}
                   for row in report["samples"] for phase in row["phases"].values()))


if __name__ == "__main__":
    sys.exit(main())
