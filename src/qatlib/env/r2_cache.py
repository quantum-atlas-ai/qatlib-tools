"""Explicit maintainer uploads of fully verified Lake revision caches.

Credential values are never included in diagnostics.  Local failure recovery
belongs to :mod:`qatlib.env.checkpoint` and cannot be published by this command.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import datetime as dt
import getpass
import hashlib
import hmac
from itertools import islice
import json
import os
from pathlib import Path
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import time
from urllib.parse import quote, urlparse
import urllib.error
import urllib.request

from qatlib.project.envvars import env_value
from qatlib.env.admission import CacheError
from qatlib.env.artifact_state import archive_descriptor, manifest_contents, parse_manifest

R2_ENDPOINT = ""
REGION = "auto"
SERVICE = "s3"
# Compatibility registration point for callers; shared code owns no package names.
KEY_VARIABLES: dict[str, str] = {}
_KEY_VARIABLE = re.compile(r"LAKE_(?:[A-Z0-9_]+_)?CACHE_KEY\Z")


def cache_endpoint(env: dict[str, str] | None = None) -> str:
    value = env_value(os.environ if env is None else env, "QATLIB_R2_ENDPOINT", "").strip()
    if not value:
        raise ValueError("QATLIB_R2_ENDPOINT must be configured outside the shared package")
    return value.rstrip("/")


def credential_variables(package_name: str, env: dict[str, str] | None = None,
                         *, project: Path | None = None) -> tuple[str, ...]:
    """Select explicit aliases or a package-specific name, never a generic fallback.

    QATLIB_CACHE_KEY_VARIABLES is a JSON map from package names to variable names
    (or ordered lists of names). It contains configuration, never credential values.
    A caller must explicitly opt a particular package into LAKE_CACHE_KEY.
    """
    if not package_name:
        return ()
    values = os.environ if env is None else env
    configured = KEY_VARIABLES.get(package_name)
    if project is not None:
        from qatlib.project.config import load_config
        configured = load_config(project, values).metadata.get("cache_key_variable", configured)
    aliases = json.loads(values.get("QATLIB_CACHE_KEY_VARIABLES", "{}"))
    if not isinstance(aliases, dict):
        raise ValueError("QATLIB_CACHE_KEY_VARIABLES must be a JSON object")
    configured = aliases.get(package_name, configured)
    if configured is None:
        stem = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", package_name)
        stem = re.sub(r"[^A-Za-z0-9]+", "_", stem).strip("_").upper()
        if not stem:
            raise ValueError("package name cannot form a credential variable")
        configured = "LAKE_" + stem + "_CACHE_KEY"
    variables = (configured,) if isinstance(configured, str) else tuple(configured) if isinstance(configured, list) else ()
    if not variables or not all(isinstance(name, str) and _KEY_VARIABLE.fullmatch(name) for name in variables):
        raise ValueError("cache credential aliases must be LAKE_<scope>_CACHE_KEY variable names")
    return tuple(dict.fromkeys(variables))


def package_environment(package_name: str, env: dict[str, str], *, project: Path | None = None) -> dict[str, str]:
    """Remove inherited native credentials before running a workspace or its deps."""
    result = dict(env)
    generic = result.pop("LAKE_CACHE_KEY", "").strip()
    variables = credential_variables(package_name, env, project=project)
    if variables == ("LAKE_CACHE_KEY",):
        stem = re.sub(r"[^A-Za-z0-9]+", "_", package_name).strip("_").upper()
        variables = ("LAKE_" + stem + "_CACHE_KEY", *variables)
    if package_name and variables != credential_variables(package_name, env):
        aliases = json.loads(result.get("QATLIB_CACHE_KEY_VARIABLES", "{}"))
        aliases[package_name] = list(variables)
        result["QATLIB_CACHE_KEY_VARIABLES"] = json.dumps(aliases)
    dedicated = next((name for name in variables if name != "LAKE_CACHE_KEY"), None)
    if "LAKE_CACHE_KEY" in variables and dedicated and not result.get(dedicated, "").strip() and generic:
        result[dedicated] = generic
    return result


def native_key_environment(env: dict[str, str], key: str) -> dict[str, str]:
    """Bind an already selected bucket credential only for one native child call."""
    result = dict(env)
    result.pop("LAKE_CACHE_KEY", None)
    if key.strip():
        result["LAKE_CACHE_KEY"] = key.strip()
    return result


def default_key_file(env: dict[str, str] | None = None, *, read=True) -> Path:
    from qatlib.locations import secrets_path
    return secrets_path(os.environ if env is None else env, read=read)


def _private_path(path: Path, *, directory: bool = False) -> None:
    if path.is_symlink():
        raise PermissionError(f"refusing symlinked R2 credential {'directory' if directory else 'file'}: {path}")
    info = path.stat()
    expected = 0o700 if directory else 0o600
    if os.name != "nt" and (stat.S_IMODE(info.st_mode) != expected or info.st_uid != os.getuid()):
        raise PermissionError(f"R2 credential {'directory' if directory else 'file'} must be owned by the current user with mode {oct(expected)}: {path}")
    if directory and not stat.S_ISDIR(info.st_mode):
        raise PermissionError(f"R2 credential parent is not a directory: {path}")
    if not directory and not stat.S_ISREG(info.st_mode):
        raise PermissionError(f"R2 credential path is not a regular file: {path}")


def parse_key_file(path: Path, *, check_permissions: bool = True) -> dict[str, str]:
    path = Path(path).expanduser()
    if not path.exists() and not path.is_symlink():
        return {}
    if check_permissions:
        _private_path(path.parent, directory=True)
        _private_path(path)
    entries = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" in line:
            name, value = line.split("=", 1)
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            if not _KEY_VARIABLE.fullmatch(name.strip()):
                raise ValueError("unsupported variable in R2 credential file")
            entries[name.strip()] = value
        elif ":" in line:
            entries.setdefault("LAKE_CACHE_KEY", line)
        else:
            raise ValueError("malformed R2 credential file (expected KEY=VALUE or AK:SK)")
    return entries


def _valid_key(value: str) -> bool:
    return bool(re.fullmatch(r"[^:\s=]+:[^:\s]+", value)) and len(value) >= 20


def save_key_file(path: Path, key_value: str, var_name: str = "LAKE_CACHE_KEY") -> None:
    """Save a canonical bucket key without relaxing existing path permissions."""
    if not _valid_key(key_value.strip()):
        raise ValueError("R2 write key must have format <AccessKeyId>:<SecretAccessKey>")
    if not _KEY_VARIABLE.fullmatch(var_name):
        raise ValueError("unsupported R2 credential variable")
    path = Path(path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    _private_path(path.parent, directory=True)
    existing = parse_key_file(path)
    existing[var_name] = key_value.strip()
    # O_NOFOLLOW prevents replacing a symlink in the check/open interval.
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write("# Maintainer R2 write credentials; private mode 0600\n")
        stream.writelines(f"{name}={value}\n" for name, value in existing.items())
    _private_path(path)


def resolve_write_key(package_name: str, *, env: dict[str, str] | None = None,
                      key_file: Path | None = None, allow_prompt: bool = False,
                      persist_prompted: bool = True) -> str:
    """Resolve the bucket's permitted env names, then the selected private file."""
    values = os.environ if env is None else env
    candidates = credential_variables(package_name, values)
    variable = candidates[0]
    for name in candidates:
        value = values.get(name, "").strip()
        if value:
            if not _valid_key(value):
                raise ValueError(f"invalid R2 write credential in {name}; expected AK:SK")
            return value
    path = Path(key_file) if key_file is not None else default_key_file(values)
    entries = parse_key_file(path)
    for name in candidates:
        value = entries.get(name, "").strip()
        if value:
            if not _valid_key(value):
                raise ValueError(f"invalid R2 write credential in {path}; expected AK:SK")
            return value
    if allow_prompt and sys.stdin.isatty():
        value = getpass.getpass("R2 write key (<AK>:<SK>): ").strip()
        if not _valid_key(value):
            raise ValueError("invalid R2 write credential; expected AK:SK")
        if persist_prompted:
            save_key_file(path, value, variable)
        return value
    return ""


def detect_repo_profile(repo: Path, env=None) -> dict[str, object]:
    from qatlib.project.lake import lake_config
    config = lake_config(repo)
    name = config["name"]
    tc = (repo / "lean-toolchain").read_text(encoding="utf-8").strip()
    from qatlib.project.config import load_config
    config = load_config(repo, env)
    profile = config.metadata
    library = str(profile.get("library", name))
    tests = str(profile["tests"]) if profile.get("tests") else None
    bucket = str(profile.get("cache_bucket", ""))
    slug = str(profile.get("cache_repository", profile.get("repository", "")))
    if "://" in slug:
        from urllib.parse import urlsplit
        slug = urlsplit(slug).path.strip("/").removesuffix(".git")
    if not bucket or not slug:
        bucket, slug = "", ""
    from qatlib.env.ci import source_inputs
    return {"package": name, "bucket": bucket, "repo_slug": slug,
            "build_args": config.profile.get("build_targets", ["-KCI", library] if tests is None else [library, tests]),
            "lake_options": config.profile.get("lake_options", []),
            "tree_inputs": source_inputs(repo, library),
            "tc": tc, "tc_dir": tc.replace("/", "--").replace(":", "---")}


def resolve_artifacts_dirs(repo: Path, tc_raw: str, env: dict[str, str] | None = None) -> list[Path]:
    values = os.environ if env is None else env
    paths = []
    if values.get("LAKE_CACHE_DIR", "").strip():
        paths.append(Path(values["LAKE_CACHE_DIR"]).expanduser() / "artifacts")
    home = Path(values.get("HOME", str(Path.home())))
    elan = Path(values.get("ELAN_HOME", str(home / ".elan")))
    paths += [elan / "toolchains" / tc_raw.replace("/", "--").replace(":", "---") / "lake/cache/artifacts",
              repo / ".lake/cache/artifacts"]
    return list(dict.fromkeys(path.resolve() for path in paths if path.is_dir()))


def _run(repo: Path, env: dict[str, str], args: list[str], *, capture: bool = False):
    from qatlib.env import workspace
    return workspace.run(args, cwd=repo, env=env, capture=capture)


def compute_input_tree(repo: Path, tree_inputs: list[str], env: dict[str, str] | None = None,
                       *, revision: str = "HEAD") -> str:
    if not tree_inputs:
        raise ValueError("at least one input path is required")
    output = subprocess.check_output(["git", "rev-parse", *(f"{revision}:{item}" for item in tree_inputs)],
                                     cwd=repo, env=env, stderr=subprocess.PIPE)
    return hashlib.sha256(output.replace(b"\r\n", b"\n")).hexdigest()


def probe_manifest(url: str) -> dict:
    """Probe a public manifest with anonymous GET requests."""
    status, count, state = None, None, "transport_error"
    try:
        # Skip user curl configuration so this observation never uses a Lake write key.
        response = subprocess.run(
            ["curl", "-q", "-sS", "-L", "--globoff", "--proto", "=http,https", "--connect-timeout", "15",
             "--max-time", "30", "-w", "\n%{http_code}", "--", url],
            capture_output=True, timeout=35,
        )
        body, _, code = response.stdout.rpartition(b"\n")
        if len(code) == 3 and code.isdigit():
            status = int(code) or None
        if response.returncode == 0:
            if status == 200:
                _, count = manifest_contents(body)
                state = "valid"
            elif status == 404:
                state = "miss"
            else:
                state = "http_error"
    except CacheError:
        state = "invalid_manifest"
    except (OSError, subprocess.TimeoutExpired):
        pass
    observation = {"http_status": status, "entry_count": count, "state": state}
    if status in (400, 401, 403):
        observation["hint"] = (
            f"Anonymous public probe returned HTTP {status}. Private R2 requires an authorized "
            "read-only configuration. Use it to verify access separately. For public caches, "
            "check the revision endpoint in lake-cache.toml."
        )
    return observation


REMOTE_INSPECT_HELP = ("probe public manifests by anonymous GET; verify private R2 "
                       "with an authorized read-only configuration")


def inspect(repo: Path, *, paths=None, remote=False, env=None):
    from qatlib.env.ci import cache_service, cache_settings, profile, source_inputs, toolchain_dir
    from qatlib.env.workspace import package_name

    package = package_name(repo) if not paths or remote else None
    library, _, slug = profile(package, env=env, project=repo) if package else (None, None, None)
    paths = paths or source_inputs(repo, library)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo).decode().strip()
    tree = compute_input_tree(repo, paths, revision=head)
    toolchain = None
    if remote:
        toolchain = subprocess.check_output(["git", "show", head + ":lean-toolchain"],
                                            cwd=repo).decode("utf-8").strip()
    result = {"head_sha": head, "input_tree": tree, "paths": paths}
    if remote:
        result["remote_access"] = "anonymous"
        endpoint = cache_service(cache_settings(repo)).get("revisionEndpoint", "").rstrip("/")
        url = urlparse(endpoint)
        if not slug or not toolchain or url.scheme not in {"http", "https"} or not url.hostname \
                or url.username is not None or url.query or url.fragment:
            raise ValueError("anonymous remote inspection requires a cache repository, a toolchain, and a public "
                             "revision endpoint. Private R2 requires an authorized read-only configuration.")
        prefix = quote(f"{slug}/tc/{toolchain_dir(toolchain)}", safe="/")
        manifests = {}
        for kind, suffix in (("revision", head + ".jsonl"), ("input_tree", "inputs/" + tree + ".jsonl")):
            key = f"{prefix}/{suffix}"
            observation = probe_manifest(f"{endpoint}/{key}")
            manifests[kind] = {"key": key, **observation}
        result["manifests"] = manifests
    return result


def inspect_exit_code(result):
    return int(any(item["state"] not in {"valid", "miss"} for item in result.get("manifests", {}).values()))


def print_inspection(result):
    if result.get("remote_access"):
        print("Remote inspection uses anonymous public GET requests.", file=sys.stderr)
    print(f"input_tree={result['input_tree']} head_sha={result['head_sha']}")
    for path in result["paths"]:
        print(f"  {path}")
    for kind, manifest in result.get("manifests", {}).items():
        print(f"{kind}: {manifest['state']} HTTP={manifest['http_status']} entries={manifest['entry_count']}")
        if hint := manifest.get("hint"):
            print(hint, file=sys.stderr)


def inspect_main(repo: Path, argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="qatlib cache inspect",
                                     description="Inspect committed build inputs and optionally probe public Lake manifests")
    parser.add_argument("--path", action="append", help="Repository-relative input path, in hash order (repeatable)")
    parser.add_argument("--remote", action="store_true", help=REMOTE_INSPECT_HELP)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    result = inspect(repo, paths=args.path, remote=args.remote)
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print_inspection(result)
    return inspect_exit_code(result)


def _sign(key: bytes, value: str) -> bytes:
    return hmac.new(key, value.encode(), hashlib.sha256).digest()


def sigv4_headers(method: str, url: str, body: bytes, content_type: str | None,
                  access_key: str, secret_key: str, *, payload_sha256: str | None = None,
                  extra_headers: dict[str, str] | None = None) -> dict[str, str]:
    parsed = urlparse(url)
    now = dt.datetime.now(dt.timezone.utc)
    date, timestamp = now.strftime("%Y%m%d"), now.strftime("%Y%m%dT%H%M%SZ")
    payload = payload_sha256 or hashlib.sha256(body).hexdigest()
    values = {"host": parsed.netloc, "x-amz-content-sha256": payload, "x-amz-date": timestamp}
    values.update(extra_headers or {})
    if content_type:
        values["content-type"] = content_type
    names = ";".join(sorted(values))
    canonical = "\n".join([method, parsed.path, "", "".join(f"{key}:{values[key]}\n" for key in sorted(values)), names, payload])
    scope = f"{date}/{REGION}/{SERVICE}/aws4_request"
    signing = ("AWS4" + secret_key).encode()
    for value in (date, REGION, SERVICE, "aws4_request"):
        signing = _sign(signing, value)
    signature = _sign(signing, "\n".join(["AWS4-HMAC-SHA256", timestamp, scope, hashlib.sha256(canonical.encode()).hexdigest()])).hex()
    headers = {"x-amz-content-sha256": payload, "x-amz-date": timestamp,
               "Authorization": f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, SignedHeaders={names}, Signature={signature}"}
    headers.update(extra_headers or {})
    if content_type:
        headers["Content-Type"] = content_type
    return headers


def s3_put_with_retry(url: str, body: bytes, content_type: str, access_key: str,
                      secret_key: str, max_attempts: int = 5) -> None:
    for attempt in range(1, max_attempts + 1):
        try:
            request = urllib.request.Request(url, data=body, method="PUT",
                headers=sigv4_headers("PUT", url, body, content_type, access_key, secret_key))
            with urllib.request.urlopen(request, timeout=60) as response:
                if 200 <= response.status < 300:
                    return
        except (OSError, urllib.error.URLError):
            pass
        if attempt != max_attempts:
            time.sleep(min(attempt * 0.5, 3))
    # Exception objects can include request headers: expose no raw exception.
    raise RuntimeError(f"R2 PUT failed after {max_attempts} attempts: {url}")


def s3_get_optional(url: str, access_key: str, secret_key: str) -> bytes | None:
    request = urllib.request.Request(url, method="GET",
        headers=sigv4_headers("GET", url, b"", None, access_key, secret_key))
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return response.read() or None
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        raise RuntimeError(f"R2 GET rejected with HTTP {error.code}: {url}") from None
    except (OSError, urllib.error.URLError):
        raise RuntimeError(f"R2 GET transport failed: {url}") from None


def _manifest(raw: bytes) -> tuple[str, dict[str, str]]:
    header, rows, _artifacts = parse_manifest(raw)
    archives = {key: archive_descriptor(value) for key, value in rows.items()}
    if any(archive is None for archive in archives.values()):
        raise ValueError("invalid Lake archive mapping")
    return header, archives


def find_baseline_ltars(repo: Path, profile: dict[str, object], access_key: str,
                        secret_key: str, env: dict[str, str] | None = None) -> set[str]:
    effective = dict(os.environ if env is None else env)
    base = f"{cache_endpoint(effective)}/{profile['bucket']}/revisions/{profile['repo_slug']}/tc/{profile['tc_dir']}"
    ancestors = _run(repo, effective, ["git", "rev-list", "--max-count=25", "HEAD"], capture=True).splitlines()
    for sha in ancestors:
        raw = s3_get_optional(f"{base}/{sha}.jsonl", access_key, secret_key)
        if raw:
            _, rows = _manifest(raw)
            if rows:
                return set(rows.values())
    return set()


def _source_identity(repo: Path, profile: dict[str, object], env: dict[str, str]) -> tuple[str, str]:
    # Reject staged, unstaged and untracked inputs, including ignored Lean
    # files: uncommitted sources must not be published under HEAD's identity.
    paths = list(profile["tree_inputs"])
    # The audit executable and supporting Python code must also be committed;
    # otherwise a locally weakened audit could certify HEAD's strong sources.
    validation_paths = [*paths, "scripts", "python"]
    status = _run(repo, env, ["git", "status", "--porcelain", "--untracked-files=all", "--", *validation_paths], capture=True)
    if status.strip():
        raise ValueError("cache publication requires committed, clean Lean source inputs")
    ignored = _run(repo, env, ["git", "ls-files", "--others", "--ignored", "--exclude-standard", "--", *validation_paths], capture=True)
    if any(line.endswith(".lean") for line in ignored.splitlines()):
        raise ValueError("cache publication refuses ignored, untracked Lean sources")
    head = _run(repo, env, ["git", "rev-parse", "HEAD"], capture=True).strip()
    return head, compute_input_tree(repo, paths, env)


class ArtifactHashMismatch(ValueError):
    """Artifact bytes differ from their Lake content address."""


def _lake_byte_hash(data: bytes) -> str:
    """Lake's Hash.ofByteArray mixes the runtime byte hash into Hash.nil."""
    multiplier, mask = 0xc6a4a7935bd1e995, (1 << 64) - 1
    whole = len(data) & ~7
    value = 11 ^ ((len(data) * multiplier) & mask)
    for (word,) in struct.iter_unpack("<Q", memoryview(data)[:whole]):
        word = (word * multiplier) & mask
        word = ((word ^ (word >> 47)) * multiplier) & mask
        value = ((value ^ word) * multiplier) & mask
    if whole != len(data):
        value = ((value ^ int.from_bytes(data[whole:], "little")) * multiplier) & mask
    value = ((value ^ (value >> 47)) * multiplier) & mask
    value = ((value ^ (value >> 47)) * multiplier) & mask
    value = (1723 ^ value ^ (value >> 47) ^ multiplier) * multiplier & mask
    return f"{value:016x}"


def _verify_artifact_hashes(repo: Path, paths: dict[str, Path], env: dict[str, str]) -> dict[str, str]:
    """Validate bytes directly, without loading a Lake workspace or checkpointing."""
    verified = {}
    checksums = {}
    for name, path in paths.items():
        if (deadline := env_value(env, "QATLIB_STAGE_DEADLINE", None)) and time.monotonic() >= float(deadline):
            raise subprocess.TimeoutExpired("Lake artifact verification", 0)
        if not re.fullmatch(r"[0-9a-fA-F]{16}(?:\.[A-Za-z0-9._-]*)?", name):
            raise ValueError("invalid Lake artifact descriptor")
        if path not in verified:
            data = path.read_bytes()
            verified[path] = _lake_byte_hash(data), hashlib.sha256(data).hexdigest()
        native, sha256 = verified[path]
        if native != name[:16].lower():
            raise ArtifactHashMismatch("Lake artifact content hash does not match its manifest descriptor")
        checksums[name] = sha256
    return checksums


def _readable_artifact(path: Path) -> None:
    from qatlib.project.git import redirected_directory

    if redirected_directory(path) or not path.is_file():
        raise CacheError(f"cache artifact must be a regular file: {path}")
    if not stat.S_IMODE(path.stat().st_mode) & 0o444 or not os.access(path, os.R_OK):
        raise PermissionError(f"cache artifact is not readable: {path}")
    with path.open("rb") as stream:
        stream.read(1)


def restore_artifacts(project: Path, manifest: Path, service: dict, scope: str, env: dict,
                      package: str, *, fetch, measure, signed_archives=None):
    """Verify descriptors from a full manifest or an independently authenticated selection."""
    from qatlib.env.singleflight import key_locks

    descriptors, _ = manifest_contents(manifest.read_bytes())
    if signed_archives is not None:
        if not signed_archives or not signed_archives.keys() <= descriptors:
            raise CacheError("signed archive selection is empty or missing from the full manifest")
        descriptors = set(signed_archives)
    cache = Path(env["LAKE_CACHE_DIR"])
    artifacts = cache / "artifacts"
    artifacts.mkdir(exist_ok=True)
    by_hash = {}
    for name in sorted(descriptors):
        by_hash.setdefault(name.split(".", 1)[0], []).append(name)
    deadline = env.get("QATLIB_STAGE_DEADLINE")
    groups = iter(by_hash.items())
    while batch := dict(islice(groups, 64)):
        # Existing immutable objects need no exclusive lock. The caller holds
        # the shared maintenance lock through artifact and mapping registration.
        missing = [key for key, names in batch.items() if any(not (artifacts / name).exists() for name in names)]
        with key_locks(cache, ("artifact:" + key.lower() for key in missing),
                       deadline=float(deadline) if deadline else None):
            _restore_artifact_batch(project, cache, batch, service, scope, env, package, fetch, measure,
                                    signed_archives=signed_archives)


def _restore_artifact_batch(project, cache, batch, service, scope, env, package, fetch, measure, *,
                            signed_archives=None):
    artifacts = cache / "artifacts"
    paths, missing, downloads = {}, {}, {}
    sources = {}
    for content_hash, names in batch.items():
        for name in names:
            target = artifacts / name
            if target.exists() or target.is_symlink():
                _readable_artifact(target)
                paths[name] = target
                sources.setdefault(content_hash, target)
            else:
                missing[name] = target
    scratch = tempfile.TemporaryDirectory(prefix="qatlas-artifacts-", dir=cache) if missing else nullcontext()
    with scratch as temporary:
        staging = Path(temporary) if temporary is not None else None
        for name in missing:
            content_hash = name.split(".", 1)[0]
            if content_hash not in sources:
                sources[content_hash] = downloads[content_hash] = staging / (content_hash + ".download")
            paths[name] = sources[content_hash]
        if downloads:
            endpoint = service.get("artifactEndpoint", "").rstrip("/")
            if not endpoint:
                raise CacheError(f"cache artifact endpoint is missing for {package}")
            with measure("r2-artifacts", package=package, downloads=len(downloads)):
                fetch(downloads, endpoint, scope, project, env, package, staging)
        try:
            checksums = _verify_artifact_hashes(project, paths, env)
        except ArtifactHashMismatch as error:
            raise CacheError(f"corrupt cache artifact content for {package}; native hash validation failed") from error
        if signed_archives is not None and any(checksums[name] != signed_archives[name] for name in paths):
            raise CacheError(f"cache artifact SHA-256 differs from signed evidence for {package}")
        for index, (name, target) in enumerate(missing.items()):
            source = staging / f"install-{index}"
            shutil.copyfile(paths[name], source)
            if hashlib.sha256(source.read_bytes()).hexdigest() != checksums[name]:
                raise CacheError(f"cache artifact changed during verification: {name}")
            source.chmod(0o444)
            try:
                if os.name == "nt":
                    source.rename(target)
                else:
                    os.link(source, target)
            except FileExistsError:
                _readable_artifact(target)
                try:
                    installed = _verify_artifact_hashes(project, {name: target}, env)
                    if signed_archives is not None and installed[name] != signed_archives[name]:
                        raise CacheError(f"concurrent cache artifact differs from signed evidence for {package}")
                except ArtifactHashMismatch as error:
                    raise CacheError(f"concurrently installed corrupt cache artifact: {name}") from error


def verified_upload_plan(repo: Path, env: dict[str, str], *, build: bool = False,
                         fresh_output: Path | None = None) -> dict:
    """Validate complete targets and kernel audit before constructing any upload."""
    from qatlib.env.ci import complete_outputs_manifest
    from qatlib.env.checkpoint import local_identity
    repo = Path(repo).resolve()
    profile = detect_repo_profile(repo, env)
    identity = _source_identity(repo, profile, env)
    files_identity = local_identity(repo)
    output = fresh_output or repo / ".lake/outputs.jsonl"
    lake = ["lake", *profile["lake_options"]]
    if build:
        _run(repo, env, [*lake, "--fail-fast", "build", *profile["build_args"], "-o", str(output)])
    # A prior partial output file is not evidence.  Both complete build
    # freshness and the repository's kernel audit must succeed on this run.
    _run(repo, env, [*lake, "--no-build", "build", *profile["build_args"],
                     *(["-o", str(output)] if fresh_output else [])])
    _run(repo, env, [*lake, "test"])
    if not output.is_file():
        raise ValueError("a complete Lake build must write the output manifest before publishing")
    complete_outputs_manifest(repo, output, Path(env["LAKE_CACHE_DIR"]), None, env)
    raw = output.read_bytes()
    _, rows = _manifest(raw)
    if not rows:
        raise ValueError("refusing to publish an empty revision manifest")
    artifacts = resolve_artifacts_dirs(repo, str(profile["tc"]), env)
    paths = {}
    for name in set(rows.values()):
        found = next((directory / name for directory in artifacts if (directory / name).is_file()), None)
        if found is None or found.is_symlink() or found.stat().st_size == 0:
            raise ValueError(f"missing or invalid Lake artifact: {name}")
        paths[name] = found
    checksums = _verify_artifact_hashes(repo, paths, env)
    if _source_identity(repo, profile, env) != identity or local_identity(repo) != files_identity:
        raise ValueError("source identity changed during cache verification")
    return {"profile": profile, "head": identity[0], "tree": identity[1],
            "manifest": raw, "artifacts": paths, "artifact_sha256": checksums,
            "files_identity": files_identity}


def _publish_plan(repo, env, key, plan, *, workers=8):
    from qatlib.env.checkpoint import local_identity

    profile = plan["profile"]
    access, secret = key.split(":", 1)
    baseline = find_baseline_ltars(repo, profile, access, secret, env)
    base = f"{cache_endpoint(env)}/{profile['bucket']}"

    def upload(item):
        name, path = item
        if name not in baseline:
            body = path.read_bytes()
            if hashlib.sha256(body).hexdigest() != plan["artifact_sha256"][name]:
                raise ValueError(f"Lake artifact changed after validation: {name}")
            s3_put_with_retry(f"{base}/artifacts/{profile['repo_slug']}/{name.removesuffix('.ltar')}.art", body,
                              "application/vnd.reservoir.artifact", access, secret)

    with ThreadPoolExecutor(max_workers=workers) as executor:
        list(executor.map(upload, plan["artifacts"].items()))
    if _source_identity(repo, profile, env) != (plan["head"], plan["tree"]) or local_identity(repo) != plan["files_identity"]:
        raise ValueError("source identity changed; artifacts uploaded but revision manifests withheld")
    revisions = f"{base}/revisions/{profile['repo_slug']}/tc/{profile['tc_dir']}"
    for target in (plan["head"] + ".jsonl", "inputs/" + plan["tree"] + ".jsonl"):
        s3_put_with_retry(f"{revisions}/{target}", plan["manifest"], "application/vnd.reservoir.outputs+json-lines",
                          access, secret)


def publish_ci(repo: Path, env: dict, expected_head: str) -> dict:
    from qatlib.env import admission, budget, toolchain, workspace
    from qatlib.forge.pr_evidence import exact_sha

    head = exact_sha(expected_head)
    github = env.get("GITHUB_ACTIONS") == "true"
    gitea = env.get("GITEA_ACTIONS") == "true"
    event = env.get("GITEA_EVENT_NAME") or env.get("GITHUB_EVENT_NAME")
    ref = env.get("GITEA_REF") or env.get("GITHUB_REF", "")
    if (not (github or gitea) or event not in {"push", "workflow_dispatch"}
            or not ref.startswith("refs/heads/")
            or (env.get("GITEA_SHA") or env.get("GITHUB_SHA")) != head
            or (env.get("GITHUB_REF_PROTECTED") != "true" and env.get("QATLIB_TRUSTED_CACHE_PUBLISH") != "1")):
        raise ValueError("cache publish requires a protected CI branch run at the expected SHA")
    if workspace.git_head(repo) != head:
        raise ValueError("checkout HEAD differs from --expect-head")
    profile = detect_repo_profile(repo, env)
    aliases = credential_variables(str(profile["package"]), env, project=repo)
    key = next((env[name].strip() for name in aliases if env.get(name, "").strip()), "")
    if not _valid_key(key):
        raise ValueError("valid runner-injected cache write credential required")
    endpoint = urlparse(cache_endpoint(env))
    if (endpoint.scheme != "https" or endpoint.hostname is None or endpoint.username is not None
            or endpoint.query or endpoint.fragment):
        raise ValueError("cache publish requires a trusted HTTPS storage endpoint")
    installed = toolchain.resolve_installed_toolchain(repo, env)
    child = workspace.environment(repo, base_env=installed.environment(env), create_cache=False)
    if not child["LAKE_CACHE_DIR"]:
        raise ValueError("cache publish requires an enabled Lake artifact store")
    (repo / ".lake").mkdir(exist_ok=True)
    with budget.permission(True), tempfile.TemporaryDirectory(prefix="publish-", dir=repo / ".lake") as stage:
        plan = verified_upload_plan(repo, child, fresh_output=Path(stage) / "outputs.jsonl")
    if plan["head"] != head:
        raise ValueError("checkout changed during cache verification")
    try:
        _publish_plan(repo, child, key, plan)
    except RuntimeError as error:
        raise admission.CacheTransportError(str(error)) from error
    return {"status": "published", "head": head, "artifacts": len(plan["artifacts"])}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--build", action="store_true", help="Build complete targets before validating and uploading")
    parser.add_argument("--dry-run", action="store_true", help="Run all validation without credentials or R2 requests")
    parser.add_argument("--key-file", type=Path)
    parser.add_argument("--save-key", action="store_true", help="Explicitly prompt for and save a private maintainer key")
    parser.add_argument("--workers", type=int, default=8)
    args = parser.parse_args(argv)
    if args.workers < 1:
        parser.error("--workers must be positive")
    repo = args.repo.resolve()
    profile = detect_repo_profile(repo)
    if args.save_key:
        save_key_file(args.key_file or default_key_file(read=False), getpass.getpass("R2 write key (<AK>:<SK>): "),
                      credential_variables(str(profile["package"]), project=repo)[0])
        print("Saved private R2 credential file (mode 0600).")
        return 0
    from qatlib.env import workspace
    env = package_environment(str(profile["package"]), workspace.environment(repo), project=repo)
    plan = verified_upload_plan(repo, env, build=args.build)
    print(f"Verified {profile['repo_slug']} HEAD={plan['head']} artifacts={len(plan['artifacts'])}")
    if args.dry_run:
        return 0
    key = resolve_write_key(str(profile["package"]), env=env, key_file=args.key_file)
    if not key:
        raise ValueError("R2 write credential missing; set the package environment variable or use cache upload --save-key")
    _publish_plan(repo, env, key, plan, workers=args.workers)
    print(f"Published verified revision manifests for {profile['repo_slug']} {plan['head']}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
