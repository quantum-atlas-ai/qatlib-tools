"""Read-only inspection of the inputs and outputs of Lake cache reuse."""
from __future__ import annotations

from itertools import islice
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

from qatlib.env import diagnostics, toolchain, workspace
from qatlib.env.artifact_state import (ARTIFACT, artifact_present as _artifact_present, local_olean_issues,
                             output_data, output_issues, package_cache_warm)
from qatlib.env.resource_summary import collect_resource_summary
from qatlib.project.envvars import env_value
from qatlib.project.git import local_source, matches_repository, read_environment, source_roots, source_scope

NO_SERVER_OLEAN = "No server olean generated. Ensure the module system is enabled."
PIN = re.compile(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})\Z")
EXAMPLE_LIMIT = 8
DIRECTORY_ENTRY_LIMIT = 64
CACHE_VERIFICATION_HELP = "Verify cache mappings, artifacts and local build outputs (may be slow)"
CACHE_VERIFICATION_SKIPPED = "Deep cache verification skipped. Run doctor --verify-cache for a full check."


def _volume(path: Path) -> tuple[Path, int]:
    # Stat the resolved path (including Windows junctions) or its closest
    # existing ancestor if Lake hasn't created the destination yet.
    resolved = path.resolve()
    for candidate in (resolved, *resolved.parents):
        try:
            return candidate, candidate.stat().st_dev
        except FileNotFoundError:
            continue
    raise FileNotFoundError(path)


def _restore_mode(artifacts: Path, output: Path) -> dict:
    try:
        source, source_device = _volume(artifacts)
        target, target_device = _volume(output)
    except (OSError, RuntimeError):
        return {"mode": "unknown"}
    if os.name == "nt" and (not source_device or not target_device):
        mode = "unknown"
    elif source_device == target_device:
        mode = "hardlink_eligible"
    else:
        mode = "copy_fallback"
    return {"mode": mode, "cache_volume_at": str(source), "build_volume_at": str(target),
            "cache_device": source_device, "build_device": target_device}


def _git_head(checkout: Path, env: dict) -> str | None:
    if not (checkout / ".git").exists():
        return None
    result = subprocess.run(["git", "-C", str(checkout), "rev-parse", "--verify", "HEAD"],
                            env=env, capture_output=True, text=True, timeout=10, check=False)
    return result.stdout.strip().lower() if result.returncode == 0 else None


def _packages(project, entries, source, env, finding):
    from qatlib.project.config import load_config
    from qatlib.project.inheritance import group

    roots = source_roots(project, env, source)
    try:
        exports = load_config(project, env).exports
    except (OSError, ValueError):
        # The configuration observation is reported separately. Continue
        # inspecting the lock and locally configured source roots.
        exports = {}
    git_env = read_environment(env)
    packages = []
    for entry in entries:
        name = entry["name"].strip("«»")
        kind = entry.get("type", "git")
        checkout = project / ".lake/packages" / name
        package = {"name": name, "type": kind, "checkout": str(checkout)}
        packages.append(package)
        if kind == "path" and isinstance(entry.get("dir"), str):
            checkout = project / entry["dir"]
            package.update(checkout=str(checkout), status="present" if checkout.is_dir() else "missing")
            if not checkout.is_dir():
                finding("path_dependency_missing", checkout)
            continue
        revision = entry.get("rev")
        if kind != "git" or not isinstance(revision, str) or not PIN.fullmatch(revision):
            package["status"] = "invalid_pin"
            finding("invalid_package_pin", name, "error")
            continue
        revision = revision.lower()
        package.update(revision=revision, head=None, mirror=None)
        try:
            if any(workspace.redirected_directory(path) for path in
                   (project / ".lake", checkout.parent, checkout)):
                package["status"] = "redirected"
                finding("redirected_package_checkout", checkout, "error")
                continue
            head = _git_head(checkout, git_env)
            package.update(head=head, status="aligned" if head == revision else "mismatch" if head else "missing")
            if head == revision and roots.mirror is None:
                continue
            if head == revision:
                candidates = list(workspace.source_packages(roots.mirror, name))
            else:
                finding("package_" + package["status"], checkout)
                hint = group(exports, "packages", name).get("mirror")
                candidates = [candidate for root in roots.candidates()
                              for candidate in workspace.source_packages(root, name)]
                if path := local_source(hint, project, resolve=False):
                    candidates.insert(0, path)
                if path := local_source(entry.get("url"), project, resolve=False):
                    candidates.append(path)
            for candidate in dict.fromkeys(candidates):
                try:
                    if (matches_repository(candidate, project, entry, env=git_env)
                            and workspace.usable_git_mirror(candidate, revision, project, git_env)):
                        package["mirror"] = str(candidate)
                        break
                except (OSError, ValueError, KeyError, AttributeError, subprocess.SubprocessError):
                    continue
            if package["mirror"] is None:
                finding("local_mirror_pin_unavailable", name)
        except (OSError, subprocess.SubprocessError):
            package["status"] = "unreadable"
            finding("package_inspection_failed", checkout, "error")
    return packages


def _scan_files(root: Path, finding):
    if not root.is_dir() or workspace.redirected_directory(root):
        return

    def onerror(error):
        finding("directory_unreadable", error.filename or root, "error")

    for parent, dirs, files in os.walk(root, onerror=onerror):
        dirs[:] = sorted(name for name in dirs if not workspace.redirected_directory(Path(parent) / name))
        for name in sorted(files):
            yield Path(parent) / name


def _probe_files(root: Path, finding, *, recursive: bool):
    """Inspect at most DIRECTORY_ENTRY_LIMIT entries across this directory tree."""
    pending = [root] if root.is_dir() and not workspace.redirected_directory(root) else []
    remaining = DIRECTORY_ENTRY_LIMIT
    files = []
    complete = True
    while pending and remaining:
        directory = pending.pop()
        try:
            with os.scandir(directory) as entries:
                for entry in islice(entries, remaining):
                    remaining -= 1
                    path = Path(entry.path)
                    if os.name == "nt" and workspace.redirected_directory(path):
                        continue
                    if entry.is_file(follow_symlinks=False):
                        files.append(path)
                    elif recursive and entry.is_dir(follow_symlinks=False):
                        pending.append(path)
        except OSError:
            finding("directory_unreadable", directory, "error")
            complete = False
    return files, complete and remaining > 0


def _inspect_cache(cache: Path, finding, *, verify_cache: bool) -> dict:
    artifacts, outputs = cache / "artifacts", cache / "outputs"
    report = {"path": str(cache), "resolved_path": str(cache.resolve()),
              "artifact_files": 0, "output_mappings": 0, "output_scopes": {}, "scanned": False,
              "verification_mode": "full" if verify_cache else "fast"}
    if not verify_cache:
        report.update(verification_note=CACHE_VERIFICATION_SKIPPED, counts_complete=False)
    ancestors = cache.parents if os.name == "nt" else ()
    for directory in (*ancestors, cache, artifacts, outputs):
        if workspace.redirected_directory(directory):
            finding("redirected_cache_directory", directory, "error")
            return report
        if directory.exists() and not directory.is_dir():
            finding("invalid_cache_directory", directory, "error")
            return report
    artifacts_complete = outputs_complete = True
    if verify_cache:
        if artifacts.is_dir():
            with os.scandir(artifacts) as entries:
                report["artifact_files"] = sum(
                    bool(ARTIFACT.fullmatch(entry.name)) and entry.is_file(follow_symlinks=False) for entry in entries
                )
        output_files = _scan_files(outputs, finding)
    else:
        artifact_files, artifacts_complete = _probe_files(artifacts, finding, recursive=False)
        report["artifact_files"] = sum(bool(ARTIFACT.fullmatch(path.name)) for path in artifact_files)
        output_files, outputs_complete = _probe_files(outputs, finding, recursive=True)
        report["counts_complete"] = artifacts_complete and outputs_complete
    for path in output_files:
        if path.suffix != ".json" or workspace.redirected_directory(path):
            continue
        scope = path.parent.relative_to(outputs).as_posix()
        report["output_scopes"][scope] = report["output_scopes"].get(scope, 0) + 1
        report["output_mappings"] += 1
        if verify_cache:
            try:
                for code, name in output_issues(output_data(path), artifacts):
                    finding(code, f"{path} -> {name}" if name else path)
            except (OSError, ValueError, KeyError):
                finding("invalid_output_mapping", path)
    if artifacts_complete and not report["artifact_files"]:
        finding("cache_artifacts_missing", artifacts)
    if outputs_complete and not report["output_mappings"]:
        code = "unmapped_cache_artifacts" if report["artifact_files"] else "cache_output_mappings_missing"
        finding(code, outputs)
    report["scanned"] = True
    return report


def _inspect_build(root: Path, cache: Path | None, finding, *, verify_cache: bool) -> dict:
    output = root / ".lake/build/lib/lean"
    source_dirs = [root]
    config = root / "lakefile.toml"
    if config.is_file():
        try:
            data = tomllib.loads(config.read_text(encoding="utf-8"))
            output = root / data.get("buildDir", ".lake/build") / data.get("leanLibDir", "lib/lean")
            source_dirs = list(dict.fromkeys(root / data.get("srcDir", ".") / target.get("srcDir", ".")
                                            for target in [{}, *data.get("lean_lib", []), *data.get("lean_exe", [])]))
        except (OSError, ValueError, TypeError, AttributeError):
            finding("lake_config_unreadable", config)
    report = {"path": str(output), "olean_files": 0}
    if cache is not None:
        report["restore"] = _restore_mode(cache / "artifacts", output)
    if any(workspace.redirected_directory(path) for path in (root / ".lake", root / ".lake/build")):
        finding("redirected_build_directory", output, "error")
        return report
    if not verify_cache:
        files, complete = _probe_files(output, finding, recursive=True)
        report["olean_files"] = sum(path.suffix == ".olean" and _artifact_present(path) for path in files)
        report["counts_complete"] = complete
        return report
    oleans = dict.fromkeys(path if path.name.endswith(".olean") else path.with_suffix("")
                           for path in _scan_files(output, finding)
                           if path.name.endswith((".olean", ".olean.server", ".olean.private")))
    for olean in oleans:
        if _artifact_present(olean):
            report["olean_files"] += 1
        rel = olean.relative_to(output).with_suffix(".lean")
        source = next((base / rel for base in source_dirs if (base / rel).is_file()), None)
        for code, path in local_olean_issues(olean, source):
            finding(code, path)
    return report


MESSAGES = {
    "toolchain_lock_unreadable": "Select an explicit Lean release in lean-toolchain.",
    "toolchain_override_mismatch": "ELAN_TOOLCHAIN differs from the locked Lean release.",
    "toolchain_incomplete": "Install the locked toolchain or check the real toolchain path.",
    "manifest_unreadable": "Check lake-manifest.json and its private .lake/packages layout.",
    "invalid_package_pin": "The manifest entry has an invalid or unsupported pin.",
    "path_dependency_missing": "The manifest's local path dependency is missing.",
    "redirected_package_checkout": "The package checkout uses redirected working state.",
    "package_missing": "The pinned package checkout has no readable Git HEAD.",
    "package_mismatch": "The worktree package HEAD differs from the manifest pin.",
    "local_mirror_pin_unavailable": "No usable local mirror contains the pinned commit.",
    "package_inspection_failed": "The local Git package inspection failed.",
    "redirected_cache_directory": "Cache directory is a symlink or reparse point. Set LAKE_CACHE_DIR to the real directory.",
    "invalid_cache_directory": "Expected a cache directory.",
    "directory_unreadable": "A directory could not be scanned.",
    "cache_artifacts_missing": "No content-addressed artifact files found.",
    "cache_output_mappings_missing": "No native output mappings found.",
    "unmapped_cache_artifacts": "Artifacts exist but output mappings are absent. Check cache registration or publication.",
    "unregistered_package_revision": "The locked revision manifest exists but its package has no registered outputs.",
    "invalid_output_mapping": "A native Lake output mapping could not be read.",
    "invalid_artifact_descriptor": "The mapped artifact descriptor is invalid.",
    "missing_cache_artifact": "A mapped artifact file is absent, empty or unreadable.",
    "missing_cache_olean": "The mapped base .olean file is absent, empty or unreadable.",
    "missing_cache_server_olean": "The mapped .olean.server file is absent, empty or unreadable.",
    "missing_olean_descriptor": "The native output mapping has no base .olean descriptor.",
    "missing_server_olean_descriptor": NO_SERVER_OLEAN + " The module mapping lacks a .olean.server descriptor.",
    "missing_local_server_olean": NO_SERVER_OLEAN + " A local module-system output is partial.",
    "missing_local_olean": "A local .olean is absent, empty or unreadable.",
    "lake_config_unreadable": "The Lake TOML configuration could not be read.",
    "redirected_build_directory": "The build directory uses redirected working state.",
    "lean_source_unreadable": "Could not check whether the Lean source uses the module system.",
}


def inspect(project: Path, env: dict, *, source: Path | None = None,
            stop_on_missing_toolchain: bool = False, verify_cache: bool = False,
            include_resource_summary: bool = True) -> dict:
    with source_scope(project, env, source) as roots:
        return _inspect(roots.project, env, roots, stop_on_missing_toolchain, verify_cache, include_resource_summary)


def _inspect(project, env, roots, stop_on_missing_toolchain, verify_cache, include_resource_summary):
    findings = {}

    def finding(code, example, severity="warning"):
        entry = findings.setdefault(code, {"code": code, "severity": severity, "message": MESSAGES[code],
                                           "count": 0, "examples": []})
        entry["count"] += 1
        if len(entry["examples"]) < EXAMPLE_LIMIT:
            entry["examples"].append(str(example))

    report = {"schema_version": 1, "project": str(project), "platform": sys.platform, "toolchain": {}, "packages": [],
              "cache": None, "builds": []}
    locked = None
    try:
        locked = toolchain.locked_toolchain(project)
        prefix = diagnostics.toolchain_prefix(locked, env)
        suffix = ".exe" if sys.platform == "win32" else ""
        missing = [name for name in (f"bin/lean{suffix}", f"bin/lake{suffix}", "lib/lean/Init.olean")
                   if not (prefix / name).is_file()]
        report["toolchain"] = {"locked": locked, "prefix": str(prefix), "resolved_prefix": str(prefix.resolve()),
                               "elan": shutil.which("elan", path=env.get("PATH", "")), "missing": missing}
        if missing:
            finding("toolchain_incomplete", prefix, "error")
        if env.get("ELAN_TOOLCHAIN", locked) != locked:
            finding("toolchain_override_mismatch", "ELAN_TOOLCHAIN", "error")
        try:
            installed = toolchain.resolve_installed_toolchain(project, env)
            report["toolchain"]["status"] = "installed"
            report["toolchain"]["prefix"] = str(installed.root)
        except toolchain.ToolchainMissing as error:
            report["toolchain"].update(status="missing", detail=str(error))
            if not missing and env.get("ELAN_TOOLCHAIN", locked) == locked:
                finding("toolchain_incomplete", prefix, "error")
    except (OSError, ValueError, RuntimeError):
        finding("toolchain_lock_unreadable", project / "lean-toolchain", "error")
        report["toolchain"].update(status="missing", detail="select an explicit Lean release in lean-toolchain")
    if stop_on_missing_toolchain and report["toolchain"].get("status") == "missing":
        report.update(findings=list(findings.values()), status="error")
        if include_resource_summary:
            report["resource_summary"] = collect_resource_summary(project, env)
        return report
    try:
        entries = workspace.manifest(project)["packages"]
        if not isinstance(entries, list):
            raise TypeError("expected a package list")
        report["mirror_root"] = str(roots.mirror) if roots.mirror else None
        report["packages"] = _packages(project, entries, None, env, finding)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        finding("manifest_unreadable", project / "lake-manifest.json", "error")
    cache = None
    if locked or env.get("LAKE_CACHE_DIR"):
        try:
            cache = workspace.cache_directory(project, env)
            report["cache"] = (_inspect_cache(cache, finding, verify_cache=verify_cache)
                               if cache is not None else
                               {"state": "disabled", "verification_mode": "full" if verify_cache else "fast"})
        except (OSError, ValueError, RuntimeError):
            finding("directory_unreadable", cache or "LAKE_CACHE_DIR", "error")
    if cache is not None and report["cache"] and report["cache"]["scanned"]:
        for package in report["packages"]:
            if revision := package.get("revision"):
                name = package["name"]
                namespace = cache / "revisions" / name
                revision_map = namespace / f"{revision}.jsonl"
                output_count = report["cache"]["output_scopes"].get(name, 0)
                try:
                    has_revision_map = (not any(workspace.redirected_directory(path) for path in
                                                (namespace.parent, namespace))
                                        and _artifact_present(revision_map))
                except OSError:
                    has_revision_map = False
                    finding("directory_unreadable", namespace, "error")
                package["cache"] = {"output_mappings": output_count,
                                    "locked_revision_manifest": str(revision_map) if has_revision_map else None}
                if has_revision_map and not output_count and report["cache"].get("counts_complete", True):
                    finding("unregistered_package_revision", revision_map)
    roots = [project, *(Path(pkg["checkout"]) for pkg in report["packages"]
                        if pkg["status"] in {"aligned", "mismatch", "present"})]
    for root in dict.fromkeys(roots):
        try:
            build = _inspect_build(root, cache, finding, verify_cache=verify_cache)
            build["verified_cache_candidate"] = bool(verify_cache and cache and package_cache_warm(
                project, root, {**env, "LAKE_CACHE_DIR": str(cache)}))
            report["builds"].append(build)
        except (OSError, RuntimeError):
            finding("directory_unreadable", root, "error")
    report["findings"] = list(findings.values())
    errors = any(item["severity"] == "error" for item in findings.values())
    report["status"] = "error" if errors else "warning" if findings else "ok"
    if include_resource_summary:
        report["resource_summary"] = collect_resource_summary(project, env, cache=cache)
    return report


def run(project: Path, env: dict, *, source: Path | None, as_json: bool, verify_cache: bool = False) -> int:
    report = inspect(project, env, source=source, verify_cache=verify_cache)
    if as_json:
        print(json.dumps(report, indent=2))
    else:
        _print_report(report)
    return int(report["status"] == "error")


def _print_report(report: dict) -> None:
    print(f"Lake environment for {report['project']} [{report['status']}]")
    if toolchain_report := report["toolchain"]:
        print(f"Toolchain {toolchain_report['locked']} at {toolchain_report['resolved_prefix']}")
        if toolchain_report["missing"]:
            print("  Missing " + ", ".join(toolchain_report["missing"]))
    for package in report["packages"]:
        print(f"Package {package['name']} [{package['status']}]")
        if package.get("revision"):
            print(f"  Pin {package['revision']}, HEAD {package['head'] or 'unavailable'}")
        if package.get("mirror"):
            print(f"  Usable local mirror {package['mirror']}")
        if package_cache := package.get("cache"):
            print(f"  {package_cache['output_mappings']} package output mappings")
            if revision_map := package_cache["locked_revision_manifest"]:
                print(f"  Locked revision manifest {revision_map}")
    if cache := report["cache"]:
        if cache.get("state") == "disabled":
            print("Lake cache disabled")
        else:
            qualifier = "at least " if not cache.get("counts_complete", True) else ""
            print(f"Lake cache {cache['resolved_path']} ({qualifier}{cache['artifact_files']} artifacts, "
                  f"{qualifier}{cache['output_mappings']} output mappings)")
            if note := cache.get("verification_note"):
                print(f"  {note}")
    restore_messages = {
        "hardlink_eligible": "same volume, hardlink eligible with copy fallback",
        "copy_fallback": "different volumes, Lake copies restored artifacts",
        "unknown": "volume relationship unknown",
    }
    for build in report["builds"]:
        restore = restore_messages[build["restore"]["mode"]] if "restore" in build else "cache path unavailable"
        qualifier = "at least " if not build.get("counts_complete", True) else ""
        print(f"Build output {build['path']} ({qualifier}{build['olean_files']} .olean files, {restore})")
    for alert in report.get("resource_summary", {}).get("alerts", []):
        print(f"Resource alert for {alert['volume']} volume ({alert['code']})")
    for finding in report["findings"]:
        print(f"{finding['severity'].upper()} ({finding['count']}) {finding['message']}")
        for example in finding["examples"]:
            print(f"  {example}")
