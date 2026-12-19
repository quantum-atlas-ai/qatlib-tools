"""Shared GitHub/Gitea CI entry point driven entirely by repository profile."""
from __future__ import annotations

import argparse
from contextlib import contextmanager, nullcontext
import json
import os
import re
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import tomllib
import uuid

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from qatlib.env import gates, workspace, supervisor
from qatlib.env.artifact_state import archive_descriptor as _ltar_descr, output_data, parse_manifest, root_candidate
from qatlib.project.envvars import env_value


def edited_build_needed(event, run_id, request, endpoint, *, workflow="build.yml"):
    """Decide whether an edited, non-draft change needs a build."""
    pull = event.get("pull_request", {})
    if pull.get("draft"):
        return False
    if event.get("action") != "edited":
        return True
    sha = pull.get("head", {}).get("sha")
    if not sha:
        return True
    payload = request(f"{endpoint}/actions/workflows/{workflow}/runs?event=pull_request&head_sha={sha}")
    rows = payload.get("workflow_runs", payload if isinstance(payload, list) else [])
    for run_record in rows:
        if run_record.get("id", 0) >= run_id or run_record.get("head_sha") != sha:
            continue
        jobs = request(f"{endpoint}/actions/runs/{run_record['id']}/jobs")
        job_rows = jobs.get("jobs", jobs if isinstance(jobs, list) else [])
        if any(job.get("name") == "build" and job.get("conclusion") != "skipped" for job in job_rows):
            return False
    return True


def build_gate(env=None):
    """Write a build decision for a light-lane CI job."""
    env = dict(os.environ if env is None else env)
    event_path = env.get("GITHUB_EVENT_PATH") or env.get("GITEA_EVENT_PATH")
    output_path = env.get("GITHUB_OUTPUT") or env.get("GITEA_OUTPUT")
    if not event_path:
        raise ValueError("CI event path is required")
    event = json.loads(Path(event_path).read_text(encoding="utf-8"))
    decision = not event.get("pull_request", {}).get("draft", False)
    if output_path:
        with Path(output_path).open("a", encoding="utf-8") as stream:
            stream.write("build=" + str(decision).lower() + "\n")
    print("Build gate: " + ("build required" if decision else "draft skipped"))
    return decision


def ci_value(env, name):
    return env.get("GITHUB_" + name) or env.get("GITEA_" + name, "")


def runner_environment(project, base=None):
    env = dict(os.environ if base is None else base)
    temporary = Path(env["RUNNER_TEMP"]).resolve()
    for key, subdir in {"TMPDIR": "tmp", "TMP": "tmp", "TEMP": "tmp",
                        "XDG_DATA_HOME": "xdg-data", "QATLIB_TEST_ROOT": "tests"}.items():
        path = temporary / subdir
        path.mkdir(parents=True, exist_ok=True)
        env[key] = str(path)
    python_root = str(project / "src" if (project / "src").is_dir() else project / "python")
    env["PYTHONPATH"] = python_root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    return env


# Historical extension points retained for adapters, without built-in identities.
DEV_PACKAGES = set()
SECONDARY_PACKAGES = set()
DEV_PACKAGE_NAMES = ()
SOURCE_IMPORT_CHECKERS = ()


def dev_dependency_dir(project):
    entries = workspace.manifest(project)["packages"]
    names = tuple(p["name"].strip("«»") for p in entries if not p.get("inherited"))
    if not names:
        paths = sorted(path.name for path in (project / ".lake/packages").glob("*") if path.is_dir())
        names = tuple(paths) if len(paths) == 1 else ()
    if len(names) != 1:
        raise ValueError("dependency selection is ambiguous; use an explicit project adapter")
    return workspace.package_dir(project, names)


def source_import_gate(project):
    """Select the project's declared CLI package, or its sole source checker."""
    return gates.adapt("source_import_gate", _source_import_gate, project, project=project)


def _source_import_gate(project):
    candidates = sorted({path for root in (project / "python", project / "src")
                         for path in root.glob("*/check_source_imports.py")})
    if not candidates:
        return None
    preferred = set()
    for configuration in (project / "pyproject.toml", project / "python/pyproject.toml"):
        if configuration.is_file():
            scripts = tomllib.loads(configuration.read_text(encoding="utf-8")).get("project", {}).get("scripts", {})
            preferred.update(value.split(":", 1)[0].split(".", 1)[0] for value in scripts.values()
                             if isinstance(value, str))
    selected = [path for path in candidates if path.parent.name in preferred]
    if len(selected) == 1:
        checker = selected[0]
    elif len(candidates) == 1:
        checker = candidates[0]
    else:
        raise ValueError("multiple source-import checkers; declare a unique project CLI package")

    dependencies = []
    manifest = project / "lake-manifest.json"
    if manifest.is_file():
        for dependency in workspace.manifest(project)["packages"]:
            name = dependency["name"].strip("«»")
            dependency_path = project / workspace.manifest(project).get("packagesDir", ".lake/packages") / name
            if (dependency_path / "lakefile.toml").is_file():
                dependencies += ["--dependency-repo", str(dependency_path)]

    return [sys.executable, "-B", str(checker), "--repo", ".", *dependencies]


def source_imports(project, env=None):
    """Run the configured source-import checker for a downstream workspace.

    This compatibility entry point keeps the historical call shape while
    delegating checker selection to the generic ``source_import_gate``.
    """
    project = Path(project).resolve()
    command = source_import_gate(project)
    if command is None:
        return None
    return _run_project(command, cwd=project, env=env)


def profile(package, env=None, project=None):
    return gates.adapt("profile", _profile, package, env, project)


def _profile(package, env=None, project=None):
    values = os.environ if env is None else env
    from qatlib.project.config import load_config
    configured = load_config(project, values).metadata if project is not None else {}
    library = str(configured.get("library", values.get("QATLIB_LIBRARY", package))).strip()
    tests = str(configured.get("tests", values.get("QATLIB_TEST_TARGET", ""))).strip()
    repository = str(configured.get("cache_repository", configured.get("repository", values.get("QATLIB_REPOSITORY", "")))).strip()
    if not repository and project is not None:
        from qatlib.project.lake import repository_slug
        repository = repository_slug(project)
    if "://" in repository:
        from urllib.parse import urlsplit
        repository = urlsplit(repository).path.strip("/").removesuffix(".git")
    return library, [library, tests] if tests else [library], repository


def write_key(package, env):
    # CI consumes injected credentials only; local key-file/prompt resolution
    # belongs to the explicit cache-upload command, with the same variable map.
    from qatlib.env.r2_cache import credential_variables
    return next((env.get(name, "").strip() for name in credential_variables(package, env)
                 if env.get(name, "").strip()), "")


def source_inputs(project, library):
    lakefile = project / "lakefile.toml"
    if not lakefile.is_file() and (project / "lakefile.lean").is_file():
        from qatlib.project.inheritance import project_metadata
        metadata = project_metadata(project)
        paths = metadata.get("inputs") or [path for root in metadata.get("source_roots", [])
                                          for path in (root, root + ".lean") if (project / path).exists()]
        return list(dict.fromkeys([*paths, "lakefile.lean", "qatlib.toml", "lean-toolchain", "lake-manifest.json"]))
    config = tomllib.loads(lakefile.read_text(encoding="utf-8")) if lakefile.is_file() else {}
    if config.get("lean_lib"):
        from qatlib.project.lake import libraries
        paths = []
        for lib in libraries(project):
            for root in lib.roots:
                path = lib.src_dir / root.replace(".", "/")
                for candidate in (path, path.with_suffix(".lean")):
                    if (project / candidate).exists():
                        paths.append(candidate.as_posix())
    else:
        paths = [library, library + ".lean"]
        if (project / "verification").is_dir():
            paths.append("verification")
    return list(dict.fromkeys([*paths, "lakefile.toml", "lean-toolchain", "lake-manifest.json"]))


def input_tree(project, library):
    from qatlib.env.r2_cache import compute_input_tree
    return compute_input_tree(project, source_inputs(project, library))


def toolchain_dir(raw):
    return raw.replace("/", "--").replace(":", "---")


def _source_dependency(project, env):
    entries = workspace.manifest(project)["packages"]
    selected = env.get("QATLIB_SOURCE_PACKAGE", "").strip()
    if selected:
        matches = [p for p in entries if p["name"].strip("«»") == selected]
        if len(matches) != 1:
            raise ValueError("QATLIB_SOURCE_PACKAGE must name one locked dependency")
        return matches[0]
    direct = [p for p in entries if not p.get("inherited")]
    return direct[0] if len(direct) == 1 else None


def public_repo(project, env):
    """Select checked-out sources at the locked revision for read-only gates.

    A usable object mirror may have no checkout, while a shallow dependency
    checkout is sufficient for source validation. Do not conflate the two.
    """
    entry = _source_dependency(project, env)
    if entry is None:
        return None
    locked, name = entry["rev"], entry["name"].strip("«»")
    roots = [project]
    mirror = env_value(env, "QATLIB_PKG_MIRROR", None)
    if mirror:
        roots.append(Path(mirror))
    candidates = []
    for root in roots:
        candidate = root / workspace.manifest(project).get("packagesDir", ".lake/packages") / name
        candidates.append(str(candidate))
        if source_checkout(candidate, locked, env):
            return candidate
    raise ValueError(
        f"{name} {locked}: source checks require materialized Lean sources at the locked HEAD; "
        f"no matching checkout found in {', '.join(candidates)}"
    )


def source_checkout(candidate, locked, env):
    """Materialized locked sources are usable even from a tree-filtered clone."""
    lakefile = candidate / "lakefile.toml"
    config = tomllib.loads(lakefile.read_text(encoding="utf-8")) if lakefile.is_file() else {}
    if config.get("lean_lib"):
        from qatlib.project.lake import libraries
        roots = [candidate / lib.src_dir / root.replace(".", "/")
                 for lib in libraries(candidate) for root in lib.roots]
    else:
        roots = [path for path in candidate.glob("*") if not path.name.startswith(".")]
    if not any((root.is_file() and root.suffix == ".lean") or
               (root.is_dir() and any(root.rglob("*.lean"))) for root in roots):
        return False
    result = supervisor.run(["git", "-C", str(candidate), "rev-parse", "--show-toplevel", "HEAD"],
                            env={**env, "GIT_NO_LAZY_FETCH": "1"}, capture_output=True, text=True)
    lines = result.stdout.splitlines()
    if result.returncode != 0 or len(lines) != 2 \
            or Path(lines[0]).resolve() != candidate.resolve() or lines[1] != locked:
        return False
    from qatlib.env.artifact_state import SOURCE_PATHS
    from qatlib.project.git_identity import assert_clean_git_sources
    try:
        assert_clean_git_sources(candidate, expected_head=locked, reject_untracked=True,
                                 ignored_paths=(*SOURCE_PATHS, "docs/references.bib"))
    except (ValueError, OSError, subprocess.CalledProcessError):
        return False
    return True


def bibliography(project, env):
    entry = _source_dependency(project, env)
    if entry is None:
        return None
    locked, name = entry["rev"], entry["name"].strip("«»")
    mirror = env_value(env, "QATLIB_PKG_MIRROR", None)
    roots = [Path(mirror)] if mirror else []
    for root in [project, *roots]:
        candidate = root / workspace.manifest(project).get("packagesDir", ".lake/packages") / name
        bib = candidate / "docs/references.bib"
        file_at_rev = supervisor.run(
            ["git", "-C", str(candidate), "cat-file", "-e", f"{locked}:docs/references.bib"],
            env={**env, "GIT_NO_LAZY_FETCH": "1"}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        ) if locked else None
        if locked and bib.is_file() and file_at_rev and file_at_rev.returncode == 0 \
                and source_checkout(candidate, locked, env):
            return bib
    return None


def metadata_checks(run, public, module):
    flags = ["--public-repo", str(public)] if public else []
    for check, option in [("check_meta_v2", "--strict"), ("gen_v2_docs", "--check")]:
        run([sys.executable, "-B", "-m", module + "." + check, "--repo", ".", option, *flags])


def configured_lint_hooks(project):
    """Return project-configured ``[[ci.lint]]`` commands, or ``None``."""
    from qatlib.project.config import load_config
    configured = load_config(project).metadata.get("ci_lint")
    return [list(hook) for hook in configured] if configured is not None else None


def lint_hooks(project):
    """Resolve lint hooks: explicit config, legacy adapter, or none.

    Generic Tools owns no metadata schema.  Projects declare their static
    checks as ``[[ci.lint]]`` command arrays; the historical Dev v2 adapter
    discovery remains available for explicitly named legacy projects through
    ``ci.legacy_metadata_adapter`` and is never inferred for new projects.
    """
    return configured_lint_hooks(project) or []


def legacy_metadata_adapter(project):
    """Return the explicitly configured legacy Dev v2 adapter, if any."""
    from qatlib.project.config import load_config
    adapter = load_config(project).metadata.get("ci_legacy_metadata_adapter")
    if adapter is None:
        return None
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", adapter):
        raise ValueError("ci.legacy_metadata_adapter must be a Python package name")
    if not (project / "python" / adapter / "check_meta_v2.py").is_file():
        raise ValueError(f"ci.legacy_metadata_adapter: python/{adapter} is not a metadata adapter")
    return adapter


def run_legacy_metadata_checks(project, env, run, module):
    """Run the historical Dev v2 adapter checks for one explicitly named module."""
    package = project / "python" / module
    if (package / "ci_static.py").is_file():
        run([sys.executable, "-B", "-m", module + ".ci_static"])
    if (package / "check_dev_imports.py").is_file():
        run([sys.executable, "-B", "-m", module + ".check_dev_imports"])
    public = public_repo(project, env)
    if public and (package / "check_promoted_duplicates.py").is_file():
        run([sys.executable, "-B", "-m", module + ".check_promoted_duplicates", "--repo", ".",
             "--public-repo", str(public)])
    if (package / "check_references.py").is_file():
        bib = bibliography(project, env)
        run([sys.executable, "-B", "-m", module + ".check_references", *(["--bib", str(bib)] if bib else [])])
    if all((package / (check + ".py")).is_file() for check in ("check_meta_v2", "gen_v2_docs")):
        metadata_checks(run, public, module)


def mirror_main(project, env):
    key = env.get("GITEA_MIRROR_SSH_KEY", "").strip()
    if not key or ci_value(env, "EVENT_NAME") != "push" or ci_value(env, "REF") != "refs/heads/main":
        return
    configured = {}
    for path in (Path(project) / "qatlib-env.toml", Path(project) / "pyproject.toml", Path(project) / ".qatlib-env.local.toml"):
        try:
            raw = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        section = raw.get("tool", {}).get("qatlib-env", {}) if path.name == "pyproject.toml" else raw.get("tool", {}).get("qatlib-env", raw)
        if isinstance(section, dict):
            configured.update(section)
    mirror_url = env.get("GITEA_MIRROR_URL", "").strip() or str(configured.get("gitea_mirror_url", "")).strip()
    known_value = env.get("GITEA_KNOWN_HOST", "").strip() or str(configured.get("gitea_known_host", "")).strip()
    known_file = env.get("SSH_KNOWN_HOSTS", "").strip()
    if not mirror_url:
        print("Gitea mirror skipped: GITEA_MIRROR_URL is unset", file=sys.stderr)
        return
    if not known_value and not known_file:
        print("Gitea mirror skipped: GITEA_KNOWN_HOST or SSH_KNOWN_HOSTS is unset", file=sys.stderr)
        return
    try:
        with tempfile.TemporaryDirectory(dir=env["TMPDIR"]) as directory:
            path = Path(directory) / "key"
            path.write_text(key + "\n")
            path.chmod(0o600)
            known = Path(known_file) if known_file else Path(directory) / "known_hosts"
            if known_value:
                known.write_text(known_value.rstrip() + "\n")
            command = shlex.join(["ssh", "-i", str(path), "-o", "IdentitiesOnly=yes", "-o", "ConnectTimeout=15",
                                  "-o", "StrictHostKeyChecking=yes", "-o", "UserKnownHostsFile=" + str(known)])
            workspace.run(["git", "push", "--force", mirror_url,
                           "HEAD:refs/heads/main", "refs/tags/*:refs/tags/*"], cwd=project,
                          env={**env, "GIT_SSH_COMMAND": command})
    except (OSError, subprocess.CalledProcessError) as error:
        print("::warning::Gitea mirror failed: " + str(error), file=sys.stderr)


def lint(project, env):
    from qatlib.env.r2_cache import package_environment
    package = workspace.package_name(project)
    env = package_environment(package, env, project=project)
    workspace.ensure_pkg_mirror(project, env)
    def run(command):
        _run_project(command, cwd=project, env=env)
    source_gate = source_import_gate(project)
    if source_gate:
        run(source_gate)
    run(["git", "diff", "--check"])
    if (project / "python/tests").is_dir():
        run([sys.executable, "-B", "-m", "unittest", "discover", "-s", "python/tests", "-p", "test_*.py"])
    if shutil.which("lake", path=env.get("PATH")):
        run(["lake", "lint"])
    for command in lint_hooks(project):
        run(command)
    module = legacy_metadata_adapter(project)
    if module:
        run_legacy_metadata_checks(project, env, run, module)
    mirror_main(project, env)


def cache_settings(project):
    return tomllib.loads((project / "lake-cache.toml").read_text(encoding="utf-8")).get("cache", {})


def cache_service(config, *, upload=False):
    name = config.get("defaultUploadService") if upload else None
    name = name or config.get("defaultService")
    for service in config.get("service", []):
        if service["name"] == name:
            return service
    raise ValueError("configured Lake cache service is missing from lake-cache.toml")


@contextmanager
def authenticated(env, key):
    from qatlib.env.r2_cache import native_key_environment
    with tempfile.TemporaryDirectory(dir=env["TMPDIR"]) as directory:
        path = Path(directory) / ".curlrc"
        options = 'connect-timeout = 15\nmax-time = 120\nretry = 3\nretry-all-errors\n'
        if key:
            options += 'aws-sigv4 = "aws:amz:auto:s3"\nuser = ' + json.dumps(key) + '\n'
        path.write_text(options, encoding="utf-8", newline="\n")
        path.chmod(0o600)
        yield {**native_key_environment(env, key), "CURL_HOME": directory}


def select_candidate(sha, tree, ancestors, fetch):
    for key, kind in [(sha + ".jsonl", "exact"), ("inputs/" + tree + ".jsonl", "exact"),
                      *((ancestor + ".jsonl", "ancestor") for ancestor in ancestors)]:
        if fetch(key):
            return kind
    return "none"


def manifest_is_usable(path):
    try:
        return bool(parse_manifest(path.read_bytes())[1])
    except (OSError, ValueError):
        return False


def _manifest_map(path):
    if not path or not path.is_file():
        return {}
    _header, rows, _artifacts = parse_manifest(path.read_bytes())
    return {key: archive for key, data in rows.items() if (archive := _ltar_descr(data))}


def _cache_output_map(cache, package):
    """Read Lake's local output records for this package's cache scope."""
    result = {}
    for path in (cache / "outputs" / package).glob("*.json"):
        try:
            if descr := _ltar_descr(output_data(path)):
                result[path.stem] = descr
        except (OSError, ValueError, KeyError):
            continue
    return result


def _root_traces(project, build):
    """Return traces for modules belonging to ``project``'s root package only."""
    return gates.adapt("root_traces", _default_root_traces, project, build, project=project)


def _default_root_traces(project, build):
    lean = build / "lib/lean"
    if not lean.is_dir():
        return []
    traces = []
    for trace in sorted(lean.rglob("*.trace")):
        relative = trace.relative_to(lean)
        config_file = project / "lakefile.toml"
        config = tomllib.loads(config_file.read_text(encoding="utf-8")) if config_file.is_file() else {}
        roots = [project, *(project / lib.get("srcDir", config.get("srcDir", "."))
                            for lib in config.get("lean_lib", []))]
        source = next((root / relative.with_suffix(".lean") for root in roots
                       if (root / relative.with_suffix(".lean")).is_file()), project / relative.with_suffix(".lean"))
        # Dependencies have their own .lake/build tree.  The source check also
        # excludes stale traces left for deleted root-package modules.
        if not source.is_file() or ".lake/packages" in trace.parts:
            continue
        # A hot runner can retain an orphan trace after its other outputs were
        # cleaned.  It was not covered by this build target and cannot be
        # staged as an archive, so require at least one real build artifact.
        if not (lean / relative.with_suffix(".olean")).is_file() \
                and not (build / "ir" / relative.with_suffix(".c")).is_file() \
                and not (build / "ir" / relative.with_suffix(".ltar")).is_file():
            continue
        try:
            payload = json.loads(trace.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        dep_hash = payload.get("depHash")
        if isinstance(dep_hash, str) and dep_hash:
            traces.append((trace, source, dep_hash))
    return traces


def _archive_hash(path, project, env=None):
    """Return Lake's 16-hex content hash, using its sidecar or Lean fallback."""
    sidecar = Path(str(path) + ".hash")
    if sidecar.is_file():
        value = sidecar.read_text(encoding="utf-8").strip()
        if len(value) == 16 and all(c in "0123456789abcdefABCDEF" for c in value):
            return value.lower() + ".ltar"
    # A sidecar is normally written by Lake.  Keep a fallback for historical
    # unpacked caches that have an archive but lost its .hash file.
    with tempfile.TemporaryDirectory(prefix="qatlib-lake-hash-") as directory:
        helper = Path(directory) / "hash.lean"
        helper.write_text(
            "import Lake\n"
            "open Lake System\n"
            "#eval show IO Unit from do\n"
            "  let file? ← IO.getEnv \"HASH_FILE\"\n"
            "  match file? with\n"
            "  | some file =>\n"
            "    let h ← computeBinFileHash (FilePath.mk file)\n"
            "    IO.println h.hex\n"
            "  | none => pure ()\n",
            encoding="utf-8",
        )
        try:
            value = workspace.run(
                ["lake", "--no-build", "lean", str(helper)], cwd=project,
                env={**(os.environ if env is None else env), "HASH_FILE": str(path)}, capture=True,
            ).strip()
        except (OSError, subprocess.CalledProcessError):
            return None
    if len(value) == 16 and all(c in "0123456789abcdefABCDEF" for c in value):
        return value.lower() + ".ltar"
    return None


def _optional_build(command, project, env):
    try:
        workspace.run(command, cwd=project, env=env)
    except subprocess.CalledProcessError:
        pass


def _store_root_archive(project, build, cache, trace, source, env):
    """Store an archive under its own descriptor, never an inherited name."""
    lean = build / "lib/lean"
    archive = build / "ir" / trace.relative_to(lean).with_suffix(".ltar")
    if not archive.is_file():
        module = source.relative_to(project).as_posix()
        local_env = {**os.environ, **(env or {}), "LAKE_ARTIFACT_CACHE": "true"}
        _optional_build(["lake", "--no-cache", "build", module + ":ltar"], project, local_env)
        if not archive.is_file():
            module_name = ".".join(trace.relative_to(lean).with_suffix("").parts)
            _optional_build(["lake", "--no-cache", "build", "+" + module_name + ":ltar"], project, local_env)
    if not archive.is_file():
        _pack_ltar_direct(project, build, trace, env)
    descr = _archive_hash(archive, project, env) if archive.is_file() else None
    if not descr:
        raise ValueError(f"no .ltar descriptor for root module {source}")
    artifact = cache / "artifacts" / descr
    if not artifact.is_file():
        artifact.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.link(archive, artifact)
        except FileExistsError:
            pass
        except OSError:
            shutil.copy2(archive, artifact)
    return descr


def _pack_ltar_direct(project, build, trace, env=None):
    """Pack an archive directly when a historical cache has only loose outputs."""
    lean = build / "lib/lean"
    ir = build / "ir"
    relative = trace.relative_to(lean)
    archive = ir / relative.with_suffix(".ltar")
    required = [lean / relative.with_suffix(ext) for ext in (".olean", ".ilean")]
    required.append(ir / relative.with_suffix(".c"))
    if not all(path.is_file() for path in required):
        return
    archive.parent.mkdir(parents=True, exist_ok=True)
    args = ["lake", "env", "leantar", "-s", "-C", str(lean), "-C", str(ir), str(archive),
            str(relative.with_suffix(".trace"))]
    for ext in (".olean", ".olean.server", ".olean.private", ".ilean", ".ir.sig", ".ir"):
        if (lean / relative.with_suffix(ext)).is_file():
            args += ["-i", "0", str(relative.with_suffix(ext))]
    for ext in (".c", ".bc"):
        if (ir / relative.with_suffix(ext)).is_file():
            args += ["-i", "1", str(relative.with_suffix(ext))]
    _optional_build(args, project, dict(os.environ if env is None else env))


def complete_outputs_manifest(project, output, cache, candidate=None, env=None, *, inherited_output=False):
    """Repair Lake 4.35.0's header-only ``-o`` output for platform-independent packages.

    Current Lake output and package-local records take precedence over a
    previously published manifest. Loose archives are registered under their
    own content address.
    """
    header, rows, _artifacts = parse_manifest(output.read_bytes())
    mapping = {key: descr for key, value in rows.items() if (descr := _ltar_descr(value))}
    candidate_map = _manifest_map(candidate) if candidate and candidate.is_file() else {}
    traces = _root_traces(project, build := project / ".lake/build")
    if not traces:
        # Unit-test/fake build directories and targets that produce no Lean
        # modules have nothing to repair; preserve Lake's original bytes.
        return len(mapping)
    local_map = _cache_output_map(cache, workspace.package_name(project))
    for trace, source, dep_hash in traces:
        fresh = None if inherited_output else mapping.get(dep_hash)
        local = local_map.get(dep_hash)
        previous = candidate_map.get(dep_hash)
        archive = build / "ir" / trace.relative_to(build / "lib/lean").with_suffix(".ltar")
        if fresh and (cache / "artifacts" / fresh).is_file():
            descr = fresh
        elif archive.is_file():
            descr = _store_root_archive(project, build, cache, trace, source, env)
        else:
            descr = next((item for item in (local, previous) if item and (cache / "artifacts" / item).is_file()), None)
            if not descr:
                descr = _store_root_archive(project, build, cache, trace, source, env)
        mapping[dep_hash] = descr
    if traces and len(mapping) < len(traces):
        raise ValueError(
            f"incomplete root-package output manifest: {len(mapping)} mappings for {len(traces)} traces"
        )
    if traces and any(dep_hash not in mapping for _trace, _source, dep_hash in traces):
        raise ValueError("root-package trace missing from final output manifest")
    if traces and not mapping:
        raise ValueError("root package has built modules but output manifest is empty")
    output.write_text(
        header + "\n" + "\n".join(
            json.dumps([dep_hash, mapping[dep_hash]], separators=(",", ":"))
            for dep_hash in sorted(mapping)
        ) + ("\n" if mapping else ""),
        encoding="utf-8",
    )
    return len(mapping)


def restore_ltars(candidate, cache, build):
    from qatlib.env.cache import restore_ltars as default

    return gates.adapt("restore_ltars", default, candidate, cache, build)


def _run_project(command, *, cwd, env):
    return gates.adapt("command", workspace.run, command, cwd=cwd, env=env, project=cwd)


def compile_targets(project, env, targets, kind, candidate):
    from qatlib.env.prepare import phase

    output = project / ".lake/outputs.jsonl"
    command = ["lake", "--no-build", "build", *targets]
    summary = env.get("GITHUB_STEP_SUMMARY")
    returncode = None
    with phase("no-build", summary=summary, telemetry_env=env, cache_kind=kind) as observation:
        if kind == "exact":
            try:
                _run_project(command, cwd=project, env=env)
                returncode = 0
            except subprocess.CalledProcessError as error:
                if error.returncode != 3:
                    raise
                returncode = error.returncode
        observation["result"] = {None: "skipped", 0: "verified"}.get(returncode, "rejected")
        if returncode is not None:
            observation["exit_code"] = returncode
    if returncode == 0:
        shutil.copyfile(candidate, output)
    else:
        with phase("fallback-build", summary=summary, telemetry_env=env,
                   reason="no-build-rejected" if kind == "exact" else kind):
            _run_project(["lake", "--fail-fast", "build", *targets, "-o", ".lake/outputs.jsonl"],
                         cwd=project, env=env)
    with phase("output-manifest", summary=summary, telemetry_env=env):
        if not output.is_file() or not output.stat().st_size:
            raise ValueError("build produced no output manifest")
        complete_outputs_manifest(project, output, Path(env["LAKE_CACHE_DIR"]), candidate, env,
                                  inherited_output=returncode == 0)
        if _root_traces(project, project / ".lake/build") and not manifest_is_usable(output):
            raise ValueError("build produced an unusable output manifest")
    return output


def delta_manifest(output, candidate):
    lines = output.read_text().splitlines()
    previous = set(candidate.read_text().splitlines()[1:]) if candidate.is_file() else set()
    delta = sorted(set(lines[1:]) - previous)
    return "\n".join([lines[0], *delta]) + "\n", len(delta)


def may_publish(env, package=None):
    if package is None:
        return False
    key = write_key(package, env)
    return (ci_value(env, "REF") == "refs/heads/main" and
            ci_value(env, "EVENT_NAME") in {"push", "workflow_dispatch"} and bool(key))


def _prepare_build(project, env):
    from qatlib.env.prepare import phase, prepare

    with phase("prepare", summary=env.get("GITHUB_STEP_SUMMARY"), telemetry_env=env):
        prepare(project, env, account=False)


def publish_and_verify_mapping(project, auth, manifest, url, readback):
    """Put one manifest and require an immediate byte-exact readback."""
    workspace.run(["curl", "-fsS", "-X", "PUT", "-T", str(manifest), "-H",
                   "Content-Type: application/vnd.reservoir.outputs+json-lines", url],
                  cwd=project, env=auth)
    workspace.run(["curl", "-fsS", "--output", str(readback), url], cwd=project, env=auth)
    if not readback.is_file() or manifest.read_bytes() != readback.read_bytes():
        raise ValueError(f"cache manifest readback differs: {url}")


def build(project, env):
    from qatlib.env.r2_cache import package_environment
    package = workspace.package_name(project)
    env = package_environment(package, env, project=project)
    env = workspace.environment(project, base_env=env)
    env["LAKE_CONFIG"] = str(project / "lake-cache.toml")
    library, targets, repo_slug = profile(package, env, project)
    _prepare_build(project, env)
    with workspace.admitted_gate(project, env, targets):
        _build_prepared(project, env, package, library, targets, repo_slug)


def _build_prepared(project, env, package, library, targets, repo_slug):
    from qatlib.env.cache import cache_activity, compile_once
    from qatlib.env.validation import load_verification
    verification = load_verification(project)
    from qatlib.env.r2_cache import native_key_environment

    def run(command):
        _run_project(command, cwd=project, env=env)
    from qatlib.env.prepare import phase
    summary = env.get("GITHUB_STEP_SUMMARY")
    source_gate = source_import_gate(project)
    if source_gate:
        run(source_gate)
    sha = workspace.git_head(project)
    tree = input_tree(project, library)
    tc_raw = env["ELAN_TOOLCHAIN"]
    tc_dir = toolchain_dir(tc_raw)
    with tempfile.TemporaryDirectory(dir=env["TMPDIR"]) as directory:
        candidate = Path(directory) / "candidate.jsonl"
        with cache_activity(Path(env["LAKE_CACHE_DIR"])):
            kind, cached = root_candidate(project, env)
            if kind != "none":
                shutil.copyfile(cached, candidate)
        print("CACHE_HIT kind=" + kind, flush=True)
        output = compile_once(project, env, targets, lambda: compile_targets(project, env, targets, kind, candidate))
        with phase("lake-lint", summary=summary, telemetry_env=env):
            run(["lake", "lint"])
        test_ran = audit_ran = False
        if verification.runs_test:
            with phase("lake-test", summary=summary, telemetry_env=env):
                run(["lake", "test"])
            test_ran = True
        for command in verification.audit_commands():
            with phase("project-audit", summary=summary, telemetry_env=env, command=shlex.join(command)):
                run(command)
            audit_ran = True
        if not test_ran and not audit_ran:
            print("VERIFY_WARNING: project declares no test driver and no audit; "
                  "a cache built here is not kernel audited", file=sys.stderr)
        if env.get("CI_BASE_SHA") and ci_value(env, "EVENT_NAME") == "pull_request":
            run([sys.executable, "-B", "-m", "qatlib.env.check_scoped_env_lint", "--base", env["CI_BASE_SHA"]])
        publish = may_publish(env, package)
        if publish and not (test_ran or audit_ran):
            raise ValueError("refusing cache publication: no test driver and no declared audit")
        if publish:
            publish_audit = {"test": test_ran, "audit": audit_ran}
            service = cache_service(cache_settings(project), upload=True)
            canonical_base = service["revisionEndpoint"].rstrip("/") + "/" + repo_slug + "/tc/" + tc_dir
            selected_key = write_key(package, env)
            publish_env = native_key_environment(env, selected_key)
            delta, count = delta_manifest(output, candidate)
            print(f"CACHE_DELTA entries={count}", flush=True)
            delta_file = Path(directory) / "delta.jsonl"
            delta_file.write_text(delta)
            if count:
                stage = Path(directory) / "staging"
                run(["lake", "cache", "stage", str(delta_file), str(stage)])
                workspace.run(["lake", "cache", "put-staged", str(stage), "--repo=" + repo_slug,
                     "--service=" + service["name"],
                     "--toolchain=" + tc_raw,
                     "--rev=delta-" + sha + "-" + (ci_value(env, "RUN_ID") or uuid.uuid4().hex)],
                     cwd=project, env=publish_env)
            with authenticated(env, selected_key) as auth:
                for i, relative in enumerate(["inputs/" + tree + ".jsonl", sha + ".jsonl"]):
                    publish_and_verify_mapping(project, auth, output,
                                               canonical_base + "/" + relative,
                                               Path(directory) / f"readback-{i}.jsonl")
            print("CACHE_AUDIT " + json.dumps({**publish_audit, "readback": True}), flush=True)


def _run_lint(project, base_env):
    env = workspace.environment(project, base_env=base_env)
    _prepare_build(project, env)
    with workspace.admitted_gate(project, env):
        return lint(project, env)


def main(argv=None):
    from qatlib.env import admission
    from qatlib.env.budget import require_local_permission, permission
    from qatlib.env.runner_maintenance import job_scope

    parser = argparse.ArgumentParser(prog="qatlib-env ci", description=__doc__)
    parser.add_argument("command", choices=("lint", "build", "build-gate", "mirror"))
    parser.add_argument("--allow-local-heavy", action="store_true")
    admission.add_wait_option(parser)
    args = parser.parse_args(argv)
    if args.command == "build-gate":
        gates.run_gate("build_gate", gates.RunContext(Path.cwd(), os.environ))
        return 0
    project = Path.cwd().resolve()
    with job_scope(dict(os.environ), create_temp=True) as env:
        temporary = env.get("RUNNER_TEMP")
        with admission.waiting(args.wait_admission), permission(args.allow_local_heavy, full_gate=True), \
                (nullcontext(temporary) if temporary else tempfile.TemporaryDirectory(prefix="qatlas-ci-")) as directory:
            if args.command in {"lint", "build"}:
                require_local_permission(full_gate=True)
            base_env = runner_environment(project, {**env, "RUNNER_TEMP": directory})
            if args.command == "mirror":
                mirror_main(project, base_env)
            else:
                gates.run_gate(args.command, gates.RunContext(project, base_env))


def cli_main(argv=None):
    from qatlib.env import admission
    from qatlib.env.runner_ops import RunnerError

    try:
        main(argv)
        return 0
    except RunnerError as error:
        admission.report(error.exit_code, str(error), str(error))
        return error.exit_code
    except supervisor.ProcessCancelled as error:
        print("CI_CANCELLED: " + str(error), file=sys.stderr)
        admission.report(error.returncode, "cancelled", str(error))
        return error.returncode
    except subprocess.TimeoutExpired as error:
        print("CI_TIMEOUT: " + str(error), file=sys.stderr)
        admission.report(124, "timeout", str(error))
        return 124
    except (admission.ResourceError, admission.CacheError) as error:
        print("CI_FAILED: " + str(error), file=sys.stderr)
        return admission.failure(error)
    except subprocess.CalledProcessError as error:
        print("CI_FAILED: " + str(error), file=sys.stderr)
        return admission.child_failure(error)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        print("CI_FAILED: " + str(error), file=sys.stderr)
        if getattr(error, "qatlib_cache_phase", None):
            return admission.failure(error)
        return 1


if __name__ == "__main__":
    raise SystemExit(cli_main())
