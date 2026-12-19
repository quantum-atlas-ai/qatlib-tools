"""Idempotent, lock-bound workspace preparation and explicit cache diagnostics."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager, nullcontext
from functools import partial
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
import uuid
from urllib.parse import quote

from qatlib.env import admission, diagnostics, offline as local_sources, workspace, supervisor
from qatlib.env.admission import CacheError, ResourceError
from qatlib.env.artifact_state import manifest_contents, restored_revision_manifest
from qatlib.project.envvars import env_value
from qatlib.project.git import source_roots, source_scope

PREPARE_VERSION = 6
HOOK_TIMEOUT = 90.0


def hook_deadline(env):
    timeout = float(env.get("QATLIB_HOOK_TIMEOUT", HOOK_TIMEOUT))
    if not 0 < timeout <= 600:
        raise ValueError("hook timeout must be positive and at most 600 seconds")
    return min(time.monotonic() + timeout, float(env.get("QATLIB_STAGE_DEADLINE", "inf")))


def hook_policy(project, env, offline):
    from qatlib.project.inheritance import controls, root_config

    _, hook = controls(root_config(project))
    if not env.get("QATLIB_PROFILE") and hook.get("profile"):
        env = {**env, "QATLIB_PROFILE": hook["profile"]}
    return env, offline or hook.get("offline", False)


@contextmanager
def phase(name: str, *, summary=None, telemetry_env=None, **details):
    """Emit lifecycle events and optionally append completed phases to a job summary."""
    from qatlib.env.telemetry import ENV_VAR, Phase, span

    started = time.monotonic()
    def emit(state, **fields):
        record = {"phase": name, **details, "state": state, **fields}
        print("QATLIB_PHASE " + json.dumps(record, ensure_ascii=False, sort_keys=True),
              file=sys.stderr, flush=True)
        if summary and state != "start":
            try:
                with open(summary, "a", encoding="utf-8") as stream:
                    print(f"- **{name}** · {state} · {fields['elapsed_s']:.3f} s"
                          + "".join(f" · {key}={value}" for key, value in details.items()), file=stream)
            except OSError:
                print("Unable to append CI timing to GITHUB_STEP_SUMMARY", file=sys.stderr)

    emit("start")
    try:
        key = "lake_config_ms" if name == "dependency-resolution" else "cache_check_ms"
        # This legacy API also accepts caller-defined phase names, which may
        # contain arbitrary data. Only allowlisted names reach the JSONL sink.
        values = os.environ if telemetry_env is None else telemetry_env
        observed = (span(Phase(name), env=values)
                    if values.get(ENV_VAR) and name in Phase._value2member_map_ else nullcontext())
        with diagnostics.measure(key), observed:
            yield details
    except BaseException as error:
        emit("error", elapsed_s=round(time.monotonic() - started, 3), error=type(error).__name__)
        if name in {"cache-validation", "dependency-resolution", "cache-restoration",
                    "checkpoint-restore", "prepare-receipt"} and isinstance(
                        error, (ValueError, OSError, subprocess.CalledProcessError)):
            if not isinstance(error, ResourceError):
                error.qatlib_cache_phase = name
        raise
    else:
        emit("done", elapsed_s=round(time.monotonic() - started, 3))


def validate_cache(cache: Path) -> None:
    if workspace.redirected_directory(cache):
        raise CacheError(f"cache storage must not be symlinked/reparse-point: {cache}")
    cache.mkdir(parents=True, exist_ok=True)
    for directory in (cache, cache / "artifacts", cache / "outputs"):
        if workspace.redirected_directory(directory):
            raise CacheError(f"cache storage must not be symlinked/reparse-point: {directory}")
        if directory.exists():
            mode = stat.S_IMODE(directory.stat().st_mode)
            if not mode & 0o444 or not mode & 0o222 or not mode & 0o111:
                raise PermissionError(f"cache directory needs read/write/search permission: {directory}")
            if not os.access(directory, os.R_OK | os.W_OK | os.X_OK):
                raise PermissionError(f"cache directory is inaccessible: {directory}")
    # Opening a probe catches ACL/read-only mounts that mode checks cannot see.
    with tempfile.TemporaryFile(dir=cache) as probe:
        probe.write(b"cache permission probe")
        probe.flush()


def identity(project: Path, env: dict) -> str:
    from qatlib.env.gates import adapt

    return adapt("prepare_identity", _identity, project, env, project=project)


def skip_root_cache(env: dict) -> bool:
    """Use locked dependency caches without restoring root artifacts or checkpoints."""
    return env_value(env, "QATLIB_SKIP_ROOT_CACHE", "") == "1"


def _identity(project: Path, env: dict) -> str:
    digest = hashlib.sha256(b"qatlas-prepare-v2\0")
    for name in ("lean-toolchain", "lake-manifest.json", "lakefile.toml", "lakefile.lean",
                 "lake-cache.toml", "qatlib.toml", "qatlib-env.toml"):
        path = project / name
        data = path.read_bytes().replace(b"\r\n", b"\n") if path.is_file() else b""
        digest.update(name.encode() + b"\0" + data)
    digest.update(os.fsencode(Path(env["LAKE_CACHE_DIR"]).resolve()) if env.get("LAKE_CACHE_DIR") else b"disabled")
    if skip_root_cache(env):
        digest.update(b"\0skip-root-cache")
    digest.update((workspace.git_head(project) or "uncommitted").encode())
    for package in workspace.manifest(project)["packages"]:
        path = project / ".lake/packages" / package["name"].strip("«»")
        digest.update((workspace.git_head(path) or "missing").encode())
    return digest.hexdigest()


def _cache_run(command, project, env, *, allow_local_miss=False):
    # Mathlib may compile its bootstrap. Lake also needs limits for cache-only unpacking.
    building = sys.platform == "win32" or command[:2] == ["lake", "--no-build"] or command[:3] in (
        ["lake", "exe", "cache"], ["lake", "exe", "mathlib/cache"],
    )
    result = workspace._managed_child(command, cwd=project, env=env, building=building,
                                      capture_output=True)
    if allow_local_miss and command[:4] == ["lake", "--no-build", "--no-cache", "build"] and result.returncode == 3:
        return result
    if result.returncode:
        # Preserve useful diagnostics without echoing authentication/config text.
        details = (result.stderr or "") + (result.stdout or "")
        secrets = [value for name, value in env.items()
                   if value and any(word in name.upper() for word in ("KEY", "TOKEN", "PASSWORD", "SECRET"))]
        config_path = env.get("LAKE_CONFIG")
        if config_path and Path(config_path).is_file():
            config = tomllib.loads(Path(config_path).read_text(encoding="utf-8"))
            secrets.extend(service.get("s3Auth", "") for service in config.get("cache", {}).get("service", []))
        for secret in sorted(set(secrets), key=len, reverse=True):
            if secret:
                details = details.replace(secret, "[redacted]")
        diagnostic = "\n".join(details.strip().splitlines()[-12:])
        kind = "permission" if any(term in details.lower() for term in ("permission denied", "access denied", "403", "401")) else "invalid or unavailable"
        raise CacheError(f"{kind} cache: {' '.join(command[:3])} exited {result.returncode}; run qatlib doctor\n{diagnostic}")
    return result


def _fetch(url: str, destination: Path, project: Path, env: dict, package: str) -> str:
    config = ["--config", str(Path(env["CURL_HOME"]) / ".curlrc")] if env.get("CURL_HOME") else []
    result = supervisor.run(["curl", "-q", *config, "-sS", "-L", "-w", "%{http_code}", "-o", str(destination), url],
                            cwd=project, env=env, capture_output=True, text=True, timeout=180)
    if result.returncode:
        raise CacheError(f"cache transport failed (curl {result.returncode}) for {package}; remote absence is unconfirmed")
    return result.stdout.strip()


def _readable_artifact(path: Path) -> None:
    from qatlib.env.r2_cache import _readable_artifact as check
    check(path)


def _fetch_artifacts(downloads: dict[str, Path], endpoint: str, scope: str,
                     project: Path, env: dict, package: str, staging: Path) -> None:
    """One supervised curl owns bounded concurrent transfers and their statuses."""
    if not downloads:
        return
    configuration = []
    for content_hash, target in downloads.items():
        if configuration:
            configuration.append("next")
        # --next resets per-transfer auth options, so reload the same selected,
        # private curl configuration for every transfer, without copying keys.
        if env.get("CURL_HOME"):
            configuration.append("config = " + json.dumps(str(Path(env["CURL_HOME"]) / ".curlrc")))
        configuration += ["silent", "show-error", "location",
                          "url = " + json.dumps(endpoint + "/" + quote(scope, safe="/") + "/" + content_hash + ".art"),
                          "output = " + json.dumps(str(target)),
                          "write-out = " + json.dumps(content_hash + " %{http_code}\n")]
    config = staging / "curl-transfers.conf"
    config.write_text("\n".join(configuration) + "\n")
    config.chmod(0o600)
    result = supervisor.run(["curl", "-q", "--parallel", "--parallel-max", "8", "--config", str(config)],
                            cwd=project, env=env, capture_output=True, text=True,
                            timeout=float(env_value(env, "QATLIB_STAGE_TIMEOUT", "10800")) or None)
    statuses = {}
    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] in downloads:
            statuses[parts[0]] = parts[1]
    if result.returncode or set(statuses) != set(downloads):
        raise CacheError(f"cache artifact transport failed for {package} (curl {result.returncode}); manifest mappings were not registered")
    for content_hash, status in statuses.items():
        if status in {"401", "403"}:
            raise CacheError(f"cache artifact access denied with HTTP {status} for {package} ({content_hash})")
        if status != "200":
            raise CacheError(f"corrupt cache manifest for {package}: artifact returned HTTP {status} ({content_hash})")


def _restore_artifacts(project: Path, manifest: Path, service: dict, scope: str, env: dict, package: str) -> None:
    """Verify unique native artifacts before registering the unchanged full map.

    Lake 4.35's bulk downloader rewrites duplicate descriptors, including a
    read-only artifact onto itself.  Install only missing paths here, without
    weakening permissions or exposing temporary partial output mappings.
    """
    from qatlib.env.r2_cache import restore_artifacts

    validate_cache(Path(env["LAKE_CACHE_DIR"]))
    restore_artifacts(project, manifest, service, scope, env, package, fetch=_fetch_artifacts,
                      measure=partial(phase, telemetry_env=env))


def _publish_native_mappings(staged: Path, cache: Path, *, expected=None) -> int:
    """Promote validated native per-module JSON atomically, without scope links."""
    with ExitStack() as directories:
        def pin(path, *, create=False):
            handle = None
            if os.name == "nt":
                from qatlib.env.backends.windows_paths import locked_directory
                try:
                    handle = directories.enter_context(locked_directory(path, create=create))
                except (OSError, ValueError) as error:
                    raise CacheError(f"cache directory is inaccessible or symlinked/reparse-point: {path}") from error
            else:
                if workspace.redirected_directory(path):
                    raise CacheError(f"cache directory must not be symlinked/reparse-point: {path}")
                if create:
                    path.mkdir(exist_ok=True)
            if not path.is_dir():
                raise CacheError(f"cache directory is not regular: {path}")
            return handle

        pin(cache)
        pin(staged)
        pin(staged / "outputs")
        return _publish_pinned_mappings(staged, cache, pin, expected=expected)


def _publish_pinned_mappings(staged: Path, cache: Path, pin, *, expected=None) -> int:
    outputs = staged / "outputs"
    mappings = []
    # Inspect namespaces before traversing: rglob can enter Windows junctions.
    for namespace in sorted(outputs.iterdir()):
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", namespace.name):
            raise CacheError("native cache add produced an unsafe output mapping path")
        pin(namespace)
        for path in sorted(namespace.iterdir()):
            if workspace.redirected_directory(path) or not path.is_file() \
                    or not re.fullmatch(r"[0-9a-f]{16}\.json", path.name):
                raise CacheError("native cache add produced an unsafe or symlinked output mapping path")
            try:
                raw = path.read_bytes()
                record = json.loads(raw)
            except (OSError, ValueError) as error:
                raise CacheError("native cache add produced invalid output JSON") from error
            if not isinstance(record, dict) or record.get("schemaVersion") != "2026-02-25" \
                    or "data" not in record or not isinstance(record.get("service"), (str, type(None))) \
                    or any(key in record and not isinstance(record[key], str) for key in ("repo", "scope")):
                raise CacheError("native cache add produced an unsupported output schema")
            mappings.append((path, namespace.name, path.name, raw))
    if not mappings:
        raise CacheError("native cache add produced no module output mappings")
    if expected is not None:
        actual = {path.stem: json.loads(raw)["data"] for path, scope, _, raw in mappings if scope == "Qatlib"}
        if len(mappings) != len(expected) or actual != expected:
            raise CacheError("native cache registration does not match the signed Qatlib mapping")
    shared = cache / "outputs"
    pin(shared, create=True)
    if os.name == "nt":
        # All ancestors are held without write/delete sharing through replace.
        # A path recheck alone would leave a directory-substitution race.
        from qatlib.env.backends.windows_paths import replace_mapping
        for source, namespace, name, raw in mappings:
            namespace_dir = shared / namespace
            try:
                namespace_handle = pin(namespace_dir, create=True)
            except CacheError as error:
                raise CacheError(f"cache output namespace is inaccessible or symlinked/reparse-point: {namespace}") from error
            target = namespace_dir / name
            try:
                info = target.stat(follow_symlinks=False)
            except FileNotFoundError:
                info = None
            if info is not None and (not stat.S_ISREG(info.st_mode) or workspace.redirected_directory(target)):
                raise CacheError(f"cache output mapping is not a regular file: {namespace}/{name}")
            try:
                replace_mapping(source, namespace_handle, name, raw)
            except ValueError as error:
                raise CacheError(str(error)) from error
        return len(mappings)
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    # Directory descriptors keep the destination anchored even if a path is
    # replaced after inspection. Never follow an existing namespace symlink.
    with _mapping_directory(shared, flags) as outputs_fd:
        for source, namespace, name, _raw in mappings:
            try:
                os.mkdir(namespace, dir_fd=outputs_fd)
            except FileExistsError:
                pass
            try:
                namespace_fd = os.open(namespace, flags, dir_fd=outputs_fd)
            except OSError as error:
                raise CacheError(f"cache output namespace is inaccessible or symlinked: {namespace}") from error
            try:
                try:
                    info = os.stat(name, dir_fd=namespace_fd, follow_symlinks=False)
                except FileNotFoundError:
                    info = None
                if info is not None and not stat.S_ISREG(info.st_mode):
                    raise CacheError(f"cache output mapping is not a regular file: {namespace}/{name}")
                # Native writes only private staging JSON. The shared reader
                # sees either complete version; there is no truncate window.
                os.replace(source, name, dst_dir_fd=namespace_fd)
            finally:
                os.close(namespace_fd)
    return len(mappings)


@contextmanager
def _mapping_directory(path: Path, flags: int):
    descriptor = os.open(path, flags)
    try:
        yield descriptor
    finally:
        os.close(descriptor)


def _register_mappings(command: list[str], project: Path, env: dict, *, expected=None) -> None:
    cache = Path(env["LAKE_CACHE_DIR"])
    # Same-filesystem staging is outside outputs/, so running Lake builds can
    # never discover temporary registrations while the native writer truncates.
    with ExitStack() as guard:
        if os.name == "nt":
            from qatlib.env.backends.windows_paths import locked_directory
            guard.enter_context(locked_directory(cache))
        temporary = guard.enter_context(tempfile.TemporaryDirectory(prefix="qatlas-mappings-", dir=cache))
        staged = Path(temporary)
        _cache_run(command, project, {**env, "LAKE_CACHE_DIR": str(staged)})
        _publish_native_mappings(staged, cache, expected=expected)


def restore_repository(project: Path, package_root: Path, env: dict, *, package_config=None,
                       only_modules: tuple[str, ...] = (), signed_selection=None) -> str:
    """Fetch exact/input/ancestor candidates; only HTTP 404 means a remote miss."""
    if signed_selection is not None and not only_modules:
        raise CacheError("project evidence cannot authorize a complete repository restoration")
    from qatlib.env import ci
    from qatlib.env.cache import fetch_manifest
    from urllib.parse import urlsplit

    package_config = package_config or {}
    config_file = package_root / "lake-cache.toml"
    configured_endpoints = {field: package_config[key] for key, field in
                            (("revision_endpoint", "revisionEndpoint"), ("artifact_endpoint", "artifactEndpoint"))
                            if key in package_config}
    if not config_file.is_file() and len(configured_endpoints) != 2:
        return "unconfigured"
    package = workspace.package_name(package_root)
    config = ci.cache_settings(package_root) if config_file.is_file() else {}
    service_name = package_config.get("read_service", config.get("defaultService", "qatlib-read"))
    declared = next((entry for entry in config.get("service", []) if entry["name"] == service_name), None)
    if declared is None and len(configured_endpoints) != 2:
        raise CacheError(f"cache read service unavailable for {package}")
    service = {**(declared or {"name": service_name, "kind": "s3"}), **configured_endpoints}
    if configured_endpoints:
        for endpoint in (service.get("revisionEndpoint"), service.get("artifactEndpoint")):
            parsed = urlsplit(endpoint or "")
            if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.query or parsed.fragment):
                raise CacheError(f"invalid inherited cache endpoint for {package}")
    from qatlib.env.r2_cache import compute_input_tree, package_environment
    env = package_environment(package if package_root == project else "", env,
                              project=package_root if package_root == project else None)
    scope_option = "--repo="
    if package == "Physlib":
        legacy = env["ELAN_TOOLCHAIN"].replace("/", "-").replace(":", "-")
        slug = "physlib-master/" + legacy + "/physlib"
        library = "Physlib"
        scope_option = "--scope="
    else:
        # A dependency must not inherit the root project's profile overrides.
        profile_env = env if package_root == project else {
            key: value for key, value in env.items() if key not in
            {"QATLIB_LIBRARY", "QATLIB_TEST_TARGET", "QATLIB_REPOSITORY", "QATLIB_PROFILE"}}
        if package_root != project and (project / "lake-manifest.json").is_file():
            # Lake may record the local transport mirror as the checkout's origin.
            from qatlib.forge.repo_api import RepoRef
            for entry in workspace.manifest(project)["packages"]:
                locked_root = project / ".lake/packages" / entry["name"].strip("«»")
                if locked_root != package_root or entry.get("type", "git") != "git":
                    continue
                try:
                    profile_env["QATLIB_REPOSITORY"] = RepoRef.parse(entry.get("url", "")).slug
                except ValueError:
                    pass  # A path dependency or an unknown host can still have a cache profile.
                break
        library, _targets, slug = ci.profile(package, profile_env, package_root)
        slug = package_config.get("cache_scope", slug)
        if not slug:
            raise CacheError(f"cache repository is unavailable for {package}; configure its origin or repository profile")
    sha = workspace.git_head(package_root)
    if not sha:
        raise CacheError(f"cache source identity unavailable: {package_root}")
    paths = ci.source_inputs(package_root, library)
    try:
        tree = compute_input_tree(package_root, paths, env)
    except subprocess.CalledProcessError:
        tree = ""
    exact_keys = [sha + ".jsonl", *(["inputs/" + tree + ".jsonl"] if tree and package != "Physlib" else [])]
    keys = list(exact_keys)
    if not only_modules:
        ancestors = supervisor.run(["git", "rev-list", "--max-count=25", "HEAD~1"],
                                   cwd=package_root, env=env, capture_output=True, text=True)
        if ancestors.returncode == 0:
            keys.extend(s + ".jsonl" for s in ancestors.stdout.splitlines())
    endpoint = service["revisionEndpoint"].rstrip("/")
    base = endpoint + "/" + quote(slug, safe="/")
    if scope_option == "--repo=":
        base += "/tc/" + ci.toolchain_dir(env["ELAN_TOOLCHAIN"])
    # A root job's generic/private write key must never authenticate a different
    # dependency bucket. Use that dependency's explicit key or its read config.
    key_env = dict(env)
    if package_root != project:
        key_env.pop("LAKE_CACHE_KEY", None)
    split_services = config.get("defaultUploadService") not in (None, "", service["name"])
    key = service.get("s3Auth", "").strip()
    if not split_services:
        key = ci.write_key(package, key_env) or key
    if configured_endpoints:
        # Exported endpoints are anonymous readers. Only an explicitly
        # configured Lake service may use the project's credential scope.
        key = ""
    (project / ".lake").mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="qatlas-prepare-", dir=project / ".lake") as temporary:
        manifest = Path(temporary) / "candidate.jsonl"
        if configured_endpoints:
            config_file = Path(temporary) / "cache.toml"
            fields = ("name", "kind", "revisionEndpoint", "artifactEndpoint")
            config_file.write_text("[cache]\ndefaultService = " + json.dumps(service_name)
                                   + "\n[[cache.service]]\n" + "".join(
                                       f"{field} = {json.dumps(service[field])}\n"
                                       for field in fields if field in service), encoding="utf-8")
        with ci.authenticated({**env, "TMPDIR": temporary}, key) as auth:
            cache = Path(auth["LAKE_CACHE_DIR"]) if auth.get("LAKE_CACHE_DIR") else None
            deadline = auth.get("QATLIB_STAGE_DEADLINE")
            for relative in dict.fromkeys(keys):
                with phase("r2-manifest", telemetry_env=auth, package=package, key=relative) as observation:
                    status = fetch_manifest(cache, base + "/" + relative, key, manifest,
                                            lambda url, path: _fetch(url, path, project, auth, package),
                                            deadline=float(deadline) if deadline else None)
                    observation["http_status"] = int(status)
                if status == "404":
                    continue
                if status != "200":
                    raise CacheError(f"cache service returned HTTP {status} for {package}")
                if signed_selection is not None:
                    from qatlib.env.r2_cache import restore_artifacts

                    signed_selection.check_mapping(manifest.read_bytes())
                    validate_cache(Path(auth["LAKE_CACHE_DIR"]))
                    restore_artifacts(project, manifest, service, slug, auth, package, fetch=_fetch_artifacts,
                                      measure=partial(phase, telemetry_env=auth),
                                      signed_archives=signed_selection.archives)
                    signed_selection.check_mapping(manifest.read_bytes())
                elif only_modules:
                    # Native mappings are keyed by input hash. Lake resolves the requested closure.
                    manifest_contents(manifest.read_bytes())
                else:
                    _restore_artifacts(project, manifest, service, slug, auth, package)
                child_env = {**auth, "LAKE_CONFIG": str(config_file)}
                _register_mappings(["lake", "cache", "add", str(manifest), "--package=" + package,
                                    "--service=" + service_name, scope_option + slug], project, child_env,
                                   **({"expected": signed_selection.mappings} if signed_selection else {}))
                if only_modules:
                    if signed_selection is not None:
                        # All selected objects are installed. Do not let Lake retry a miss via the remote service.
                        local = Path(temporary) / "local.toml"
                        local.write_text("[cache]\n", encoding="utf-8")
                        child_env = {**child_env, "LAKE_NO_CACHE": "true", "LAKE_CONFIG": str(local)}
                    # A selected closure never certifies a warm package or a complete revision.
                    _cache_run(["lake", "--no-build", "build",
                                *(f"{package}/+{name}" for name in only_modules)], project, child_env)
                    return relative
                if package_root == project:
                    shutil.copyfile(manifest, project / ".lake/qatlas-root-cache.jsonl")
                    workspace.atomic_json(project / ".lake/qatlas-root-cache-kind.json", {
                        "kind": "exact" if relative in exact_keys else "ancestor",
                        "identity": identity(project, env),
                        "scope": package.strip("«»"),
                        "sha256": hashlib.sha256(manifest.read_bytes()).hexdigest()})
                elif relative in exact_keys and package_root in _locked_package_names(project):
                    manifest.replace(restored_revision_manifest(project, package_root.name, sha,
                                                                Path(env["LAKE_CACHE_DIR"])))
                return relative
    print(f"CACHE_MISS package={package} (HTTP 404)", file=sys.stderr)
    if package_root == project:
        for path in (project / ".lake/qatlas-root-cache.jsonl", project / ".lake/qatlas-root-cache-kind.json"):
            if path.exists():
                workspace.remove_derived(path, env)
    return "missing"


def cold_modules(project: Path, env: dict | None = None) -> int:
    """Count cold local modules in the root project's import closure."""
    from qatlib.env.budget import SourceGraph

    graph = SourceGraph(project.resolve(), os.environ if env is None else env)
    closure = graph.walk(graph.project_modules, graph.deps)
    return sum(not graph.warm(name) for name in closure & graph.modules.keys()
               if not graph.modules[name].toolchain)


def _locked_package_names(project: Path) -> dict[Path, str]:
    """Use dependency identities from Lake's lock, independently of config syntax."""
    result = {}
    for package in workspace.manifest(project)["packages"]:
        name = package["name"].strip("«»")
        result[project / ".lake/packages" / name] = name
    return result


def enforce_cold_limit(project: Path, env: dict) -> int:
    from qatlib.project.config import load_config
    from qatlib.env.budget import _permission
    count = cold_modules(project, env)
    maximum = load_config(project, env).budget.max_cold_modules
    warning = int(env_value(env, "QATLIB_COLD_WARN_MODULES", "100"))
    if maximum < 0 or warning < 0:
        raise ValueError("cold module thresholds must be nonnegative")
    if count > maximum and not _permission.get():
        raise CacheError(f"{count} cold modules exceed configured limit {maximum}; inspect qatlib doctor or use an authorized build runner")
    if warning and count > warning:
        print(f"COLD_BUILD_WARNING modules={count}; inspect qatlib doctor before compiling", file=sys.stderr)
    return count


def receipt_identity(project, env):
    from qatlib.project.config import load_config
    env = workspace.network_environment(project, env)
    config = load_config(project, env)
    cache = workspace.cache_directory(project, env)
    roots = source_roots(project, env)
    payload = {"options": config.metadata, "profile": config.profile, "promotion": config.promotion,
               "inheritance": config.inheritance, "exports": sorted(
                   (*key, value) for key, value in config.exports.items()),
               "cache": str(cache) if cache is not None else "",
               "mirror": roots.mirror, "source": roots.explicit, "primary": roots.primary,
               "hook_offline": config.hook_offline, "url_map": env.get("LAKE_PKG_URL_MAP")}
    if env.get("QATLIB_LOCKED_PACKAGE_POOL"):
        payload["locked_package_pool"] = {key: value for key, value in env.items()
                                          if key.startswith("QATLIB_LOCKED_PACKAGE_POOL")}
    config_bytes = json.dumps(payload, sort_keys=True, default=str).encode()
    return {"project": str(project), "toolchain": workspace.toolchain.locked_toolchain(project),
            "manifest_sha256": hashlib.sha256((project / "lake-manifest.json").read_bytes()).hexdigest(),
            "config_sha256": hashlib.sha256(config_bytes).hexdigest(),
            "profile": config.profile_name}


def read_receipt(project, env):
    path = project / ".lake/qatlib/prepare-receipt.json"
    if any(workspace.redirected_directory(p) for p in (path.parent.parent, path.parent, path)):
        return {"status": "unsafe"}
    if not path.is_file():
        return {"status": "absent"}
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        expected = receipt_identity(project, env)
        if record["schema_version"] == 1 and all(record[k] == v for k, v in expected.items()):
            ready = record["ready_for"]
            if not (ready["locked_dependencies"] and not _locked_dependencies(project)):
                return {"status": "current", "ready_for": ready, "preparation_status": record["status"]}
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return {"status": "stale"}


def _locked_dependencies(project):
    return not _missing_dependencies(project, workspace.manifest(project)["packages"])


def restore_mathlib_module(project: Path, env: dict, module: str) -> dict:
    """Materialize the lock and restore a single Mathlib module and its imports."""
    from qatlib.env.budget import MATHLIB_MODULE, official_mathlib_pin
    from qatlib.env.cache import cache_activity
    from qatlib.env.file_lock import locked_until
    from qatlib.env.singleflight import key_lock
    from qatlib.project.git_identity import assert_clean_git_sources

    if not MATHLIB_MODULE.fullmatch(module):
        raise ValueError("specify one Mathlib module such as Mathlib.Init")
    cache = workspace.cache_directory(project, env)
    if cache is None:
        raise CacheError("Mathlib cache restoration requires an enabled Lake cache")
    timeout = env_value(env, "QATLIB_STAGE_DEADLINE", None)
    deadline = float(timeout) if timeout else None
    measure = partial(phase, telemetry_env=env)
    lockfile = project / "lake-manifest.json"
    worktree_lock = project / ".lake/.prepare.lock"
    if workspace.redirected_directory(worktree_lock):
        raise CacheError("redirected worktree preparation lock")
    with locked_until(worktree_lock, deadline):
        before = lockfile.read_bytes()
        revision = official_mathlib_pin(project)
        if not revision:
            raise CacheError("Mathlib cache restoration requires the official Git dependency at a full locked SHA")
        with measure("cache-validation", cache=str(cache)):
            validate_cache(cache)
        with measure("dependency-resolution"):
            if not _locked_dependencies(project):
                workspace.resolve_dependencies(project, env)
            if lockfile.read_bytes() != before or not _locked_dependencies(project):
                raise CacheError("one or more dependency checkouts differ from the lock")
            root = project / ".lake/packages/mathlib"
            assert_clean_git_sources(root, expected_head=revision, reject_untracked=True,
                                     derived_prefixes=(b".lake/",))
        with measure("cache-restoration", package="mathlib", module=module):
            with cache_activity(cache, deadline=deadline), key_lock(cache, "mathlib", deadline=deadline):
                _cache_run(["lake", "exe", "mathlib/cache", "get", module], project, env)
                olean = (root / ".lake/build/lib/lean").joinpath(*module.split(".")).with_suffix(".olean")
                if not olean.is_file() or not olean.stat().st_size:
                    raise CacheError(f"Mathlib cache did not restore {module}; check the locked revision and cache availability")
            if lockfile.read_bytes() != before or workspace.git_head(root) != revision:
                raise CacheError("Mathlib lock or checkout changed during cache restoration")
    return {"status": "ok", "module": module, "revision": revision, "cache": str(cache)}


def _missing_dependencies(project, packages, *, git_env=None):
    missing = []
    for entry in packages:
        name = entry["name"].strip("«»")
        root = project / ".lake/packages" / name
        if any(workspace.redirected_directory(p) for p in (root.parent, root)):
            raise CacheError(f"redirected dependency checkout: {name}")
        if entry.get("type", "git") == "git":
            revision = entry.get("rev", "")
            if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{40}", revision):
                raise CacheError(f"invalid Git pin for {name}")
            readable = (root / ".git").exists()
            if readable:
                if git_env is None:
                    from qatlib.project.inheritance import git
                    actual = git(root, "rev-parse", "--verify", "HEAD^{commit}")
                    top = git(root, "rev-parse", "--show-toplevel")
                else:
                    actual = workspace._git_result(["-C", root, "rev-parse", "--verify", "HEAD^{commit}"],
                                                   env=git_env)
                    top = workspace._git_result(["-C", root, "rev-parse", "--show-toplevel"], env=git_env)
                readable = (actual.returncode == 0 and os.fsdecode(actual.stdout).strip() == revision
                            and top.returncode == 0
                            and Path(os.fsdecode(top.stdout.strip())).resolve() == root.resolve())
            if not readable:
                missing.append(entry)
        elif entry.get("type") == "path":
            target = (project / entry.get("dir", "")).resolve()
            if not target.is_relative_to(project) or target == project:
                raise CacheError(f"path dependency leaves project: {name}")
            if not target.is_dir():
                missing.append(entry)
        else:
            raise CacheError(f"unsupported dependency lock entry: {name}")
    return missing


def _write_hook_receipt(project, fingerprint, result, dependencies_ready, cache_ready, sources, *, contended=False):
    name = "prepare-receipt.json"
    if contended:
        # Only the lock owner may replace the shared readiness receipt.
        name = f"prepare-deferred-{uuid.uuid4().hex}.json"
    path = project / ".lake/qatlib" / name
    if any(workspace.redirected_directory(p) for p in (path.parent.parent, path.parent, path)):
        raise CacheError("redirected prepare receipt path")
    record = {"schema_version": 1, **fingerprint, "status": result["status"],
              "offline": result["offline"],
              "ready_for": {"locked_dependencies": dependencies_ready, "warm_cache": cache_ready},
              "mirror_sources": sources, "cache_stages": result.get("repositories", {}),
              "deferred": result.get("deferred", []),
              "host_capability": workspace.host_capability(),
              "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    if "package_pool" in result:
        record["package_pool"] = result["package_pool"]
    workspace.atomic_json(path, record)
    result["ready_for"] = record["ready_for"]
    result["receipt"] = str(path)


def _offline_dependencies(project, env, source, config, cache_mode, deadline, sources):
    path = project / "lake-manifest.json"
    before = path.read_bytes()
    lock = workspace.manifest(project, contents=before)
    git_env = {**local_sources.git_environment(env), "GIT_ALLOW_PROTOCOL": ""}
    missing = _missing_dependencies(project, lock["packages"], git_env=git_env)
    if cache_mode == "plan":
        return not missing
    if (project / ".lake/package-overrides.json").exists():
        raise CacheError("package overrides can replace locked dependency pins")
    try:
        mappings = local_sources.resolve(project, env, source, lock, missing, config, deadline)
    finally:
        if not path.is_file() or path.read_bytes() != before:
            raise CacheError("offline Lake dependency resolution changed lake-manifest.json")
    if mappings:
        missing = _missing_dependencies(project, lock["packages"], git_env=git_env)
        if missing:
            names = ", ".join(entry["name"] for entry in missing)
            raise CacheError(f"offline Lake did not materialize the locked dependencies: {names}")
        for name in mappings:
            sources[name.strip("«»")].update(kind="local")
    return not missing


def prepare(project: Path, env: dict, *, source=None, offline=False, account=True, hook=False,
            receipt_env=None) -> dict:
    project = Path(project).resolve()
    if hook:
        env, offline = hook_policy(project, env, offline)
        env = {**env, "QATLIB_STAGE_DEADLINE": str(hook_deadline(env))}
    with source_scope(project, env, source):
        return _prepare(project, env, offline=offline, account=account, hook=hook,
                        receipt_env=receipt_env)


def _prepare(project, env, *, offline, account, hook, receipt_env):
    from qatlib.env import checkpoint
    from qatlib.project.config import load_config
    from qatlib.env.file_lock import locked_until
    from qatlib.env.r2_cache import package_environment
    measure = partial(phase, telemetry_env=env)
    with measure("toolchain"):
        installed = workspace.toolchain.resolve_installed_toolchain(project, env)
    env = package_environment(workspace.package_name(project), installed.environment(env), project=project)
    cache = workspace.cache_directory(project, env)
    env["LAKE_CACHE_DIR"] = str(cache) if cache is not None else ""
    # Hash the requested settings. Automatic budgets use a fresh host
    # snapshot for each invocation and do not change the preparation inputs.
    if receipt_env is None:
        receipt_env = env
    timeout = env_value(env, "QATLIB_STAGE_DEADLINE", None)
    deadline = float(timeout) if timeout else None
    for path in (project / ".lake", project / ".lake/.prepare.lock"):
        if workspace.redirected_directory(path):
            raise CacheError(f"redirected worktree state: {path}")
    fingerprint = receipt_identity(project, receipt_env) if hook else {}
    config = load_config(project, env)
    cache_mode = config.profile.get("cache_mode", "restore")
    locked = workspace.manifest(project)
    sources = {entry["name"].strip("«»"): {"kind": "manifest", "revision": entry.get("rev")}
               for entry in locked["packages"]}
    result = {"version": PREPARE_VERSION, "status": "ready", "offline": offline, "reused": False,
              "profile": config.profile_name, "cache": str(cache) if cache is not None else None}
    with measure("prepare"), ExitStack() as stack:
        try:
            with measure("worktree-lock"):
                stack.enter_context(locked_until(project / ".lake/.prepare.lock", deadline))
        except subprocess.TimeoutExpired:
            if not hook:
                raise
            result.update(status="deferred", deferred=["worktree-lock"])
            _write_hook_receipt(project, fingerprint, result, False, False, sources, contended=True)
            return result
        dependencies_ready = False
        cache_ready = False
        stage = "cache-validation"
        try:
            if cache is not None:
                with measure(stage, cache=str(cache)):
                    validate_cache(cache)
            stage = "dependency-resolution"
            with measure(stage, offline=offline):
                if deadline is not None and time.monotonic() >= deadline:
                    raise subprocess.TimeoutExpired(stage, 0)
                if offline:
                    dependencies_ready = _offline_dependencies(project, env, None, config, cache_mode, deadline, sources)
                else:
                    dependencies_ready = _locked_dependencies(project)
                    if not dependencies_ready and cache_mode != "plan":
                        workspace.resolve_dependencies(project, env)
                        dependencies_ready = _locked_dependencies(project)
                if not dependencies_ready and cache_mode != "plan":
                    raise CacheError("one or more dependency checkouts are absent or differ from the lock")
            if fingerprint and receipt_identity(project, receipt_env) != fingerprint:
                raise CacheError("prepare inputs changed during dependency resolution")
            stage = "cache-restoration"
            if dependencies_ready:
                if not offline:
                    mappings = workspace.dependency_url_map(project, env=env)
                    env = {**env, "LAKE_PKG_URL_MAP": json.dumps(mappings)}
                    # A receipt may be read by another process or shared for diagnosis.
                    for name, url in mappings.items():
                        name = name.strip("«»")
                        if name in sources:
                            candidate = workspace._local_url(url, project)
                            if candidate and candidate.is_dir():
                                sources[name].update(kind="local", path=str(candidate))
                            else:
                                sources[name].update(kind="configured")
                current = identity(project, env)
                result["identity"] = current
                stamp = project / ".lake/qatlas-prepare.json"
                previous = json.loads(stamp.read_text(encoding="utf-8")) if stamp.is_file() else {}
                if (previous.get("version") == PREPARE_VERSION and previous.get("identity") == current
                        and all(Path(p).is_dir() for p in previous.get("build_dirs", []))):
                    result["reused"] = True
                if cache_mode == "restore" and (env.get("QATLIB_LOCKED_PACKAGE_POOL") or
                                                (cache is not None and not offline)):
                    _restore_packages(project, cache, env, result, deadline, previous, hook=hook,
                                      offline=offline, installed=installed)
                if cache is not None and cache_mode != "plan" and not skip_root_cache(env):
                    stage = "checkpoint-restore"
                    with measure(stage):
                        result["checkpoint"] = checkpoint.restore(project, env)
                stage = "cold-module-accounting"
                if account:
                    with measure(stage):
                        result["cold_modules"] = cold_modules(project, env) if hook else enforce_cold_limit(project, env)
                    cache_ready = result["cold_modules"] == 0
                if deadline is not None and time.monotonic() >= deadline:
                    raise subprocess.TimeoutExpired(stage, 0)
                if not offline and cache_mode == "restore":
                    result["build_dirs"] = [str(root / ".lake/build") for root in workspace.package_roots(project)
                                            if (root / ".lake/build").is_dir()]
                    workspace.atomic_json(stamp, result)
        except (subprocess.TimeoutExpired, admission.AdmissionTimeout):
            if not hook:
                raise
            result.update(status="deferred", deferred=[stage])
        if hook and (not dependencies_ready or not cache_ready):
            result["status"] = "deferred"
            result.setdefault("deferred", ["cache-restoration" if dependencies_ready else "dependency-resolution"])
        if hook:
            if receipt_identity(project, receipt_env) != fingerprint:
                raise CacheError("prepare inputs changed before writing its receipt")
            if result["status"] == "ready" and time.monotonic() >= deadline:
                result.update(status="deferred", deferred=["prepare-receipt"])
            _write_hook_receipt(project, fingerprint, result, dependencies_ready, cache_ready, sources)
        return result


def _restore_packages(project, cache, env, result, deadline, previous, *, hook,
                      offline=False, installed=None):
    from qatlib.env import locked_package_pool
    from qatlib.project.config import load_config
    from qatlib.project.inheritance import group

    config = load_config(project, env)
    repositories = result["repositories"] = {}
    roots = workspace.package_roots(project)
    names = _locked_package_names(project)
    pool = pool_rows = None
    if env.get("QATLIB_LOCKED_PACKAGE_POOL"):
        pool_rows = result["package_pool"] = {"packages": {}}
        try:
            settings = locked_package_pool.Settings.from_env(env)
            pool = locked_package_pool.WorktreePool(
                settings, project, env, config.profile.get("lake_options", []), deadline, installed)
        except locked_package_pool.ERRORS as error:
            pool_rows["configuration"] = locked_package_pool.SeedPool._failure(error)

    for root in roots[1:] + roots[:1]:
        if root == project and skip_root_cache(env):
            continue
        if deadline is not None and time.monotonic() >= deadline:
            raise subprocess.TimeoutExpired("cache restoration", 0)
        name = names.get(root) or workspace.package_name(root)
        package = group(config.exports, "packages", name)
        if package.get("enabled") is False:
            repositories[name] = "disabled"
            continue
        seed = None
        if pool is not None and root != project:
            try:
                seed = pool.seed(name)
            except locked_package_pool.ERRORS as error:
                row = locked_package_pool.SeedPool._failure(error)
            else:
                row = pool.store.materialize(seed, deadline=deadline, verify=pool.verify)
            pool_rows["packages"][name] = row
            if row["status"] == "pool_seed_hit":
                repositories[name] = "pool_seed_hit"
                continue

        if cache is not None and not offline:
            warm_mathlib = result["reused"] and previous.get("repositories", {}).get(name) == "mathlib"
            native = _restore_native_package(project, root, cache, env, name, package, deadline,
                                             hook=hook, warm_mathlib=warm_mathlib)
            repositories[name] = native
            if pool_rows is not None:
                row = pool_rows["packages"].setdefault(name, {"status": "native_restore",
                                                              "materialization_mode": "none"})
                row["native_restore"] = native
        if (seed is not None and not hook and not pool.store.settings.read_only
                and (seed.package / ".lake/build").is_dir()):
            row["publication"] = pool.store.publish(seed, deadline=deadline, verify=pool.verify)
    if pool is not None:
        locked_package_pool.record_materialization(project, pool.store.settings, pool_rows["packages"])


def _restore_native_package(project, root, cache, env, name, package, deadline, *, hook, warm_mathlib):
    from qatlib.env.artifact_state import package_cache_warm
    from qatlib.env.cache import cache_activity
    from qatlib.env.singleflight import key_lock

    with phase("cache-restoration", telemetry_env=env, package=name), cache_activity(cache, deadline=deadline):
        if package_cache_warm(project, root, env):
            return "verified-local"
        if package.get("provider", "mathlib" if name == "mathlib" else "lake") == "mathlib":
            binary = root / ".lake/build/bin" / ("cache.exe" if sys.platform == "win32" else "cache")
            if hook and not binary.is_file():
                return "deferred-bootstrap"
            # A project can define its own cache executable. Invoking it while
            # restoring Mathlib can fetch the whole root even when it is disabled.
            # Receipts from older clients cannot attest which executable ran.
            if not warm_mathlib or not binary.is_file():
                with key_lock(cache, "mathlib", deadline=deadline):
                    client = "mathlib/cache" if name == "mathlib" else "cache"
                    _cache_run(["lake", "exe", client, "get"], project, env)
            return "mathlib"
        if package:
            return restore_repository(project, root, env, package_config=package)
        return restore_repository(project, root, env)
