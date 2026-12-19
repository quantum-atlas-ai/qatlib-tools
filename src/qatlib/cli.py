"""Public command line for Lean workspaces, retrieval, caches and PR evidence."""
from __future__ import annotations

import argparse
from contextlib import nullcontext
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

from qatlib import distribution_version
from qatlib._commands.result import UsageError, emit, failure
from qatlib.env import admission, checkpoint, diagnostics, supervisor


class ParseError(UsageError):
    def __init__(self, parser, message):
        self.parser = parser
        super().__init__(message)


class ArgumentParser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, allow_abbrev=False, **kwargs)

    def error(self, message):
        raise ParseError(self, message)


def _parser():
    parser = ArgumentParser(
        prog="qatlib", description="Prepare and verify locked Lean 4 workspaces.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Exit codes\n  0 complete or hook deferred\n  1 failed\n  2 invalid arguments\n"
               "  69 dependency, cache, snapshot or index unavailable\n"
               "  75 admission busy\n  78 toolchain missing\n  124 timed out",
    )
    parser.add_argument("-V", "--version", action="version", version=f"qatlib {distribution_version()}")
    commands = parser.add_subparsers(dest="command", metavar="COMMAND")

    from qatlib._commands import init, run, runner

    init.register(commands)
    runner.register(commands)

    def project_options(command, *, profile=False, managed=False):
        command.add_argument("-C", "--project", type=Path, metavar="PATH", help="project directory (default: cwd)")
        if profile:
            command.add_argument("--profile", help="named profile from qatlib.toml")
        if managed:
            admission.add_wait_option(command)
        command.add_argument("--json", action="store_true", help="emit a JSON report")

    prepare = commands.add_parser("prepare", help="materialize the lock and restore caches")
    project_options(prepare, profile=True, managed=True)
    prepare.add_argument("--hook", action="store_true", help="use the project hook policy with a bounded setup and receipt")
    prepare.add_argument("--from", dest="source", type=Path, metavar="DIR",
                         help="look for pinned dependencies in DIR (overrides QATLIB_SOURCE_ROOT)")
    prepare.add_argument("--offline", action="store_true",
                         help="materialize exact pins from verified local Git sources without network fetches")
    prepare.add_argument("--install-toolchain", action="store_true", help="explicitly allow installing the locked release")

    build = commands.add_parser("build", help="build Lake targets under local admission")
    check = commands.add_parser("check", help="check a file, modules, or project drivers")
    for command in (build, check):
        project_options(command, profile=True, managed=True)
        command.add_argument("--no-prepare", action="store_true", help="require materialized locked dependencies")
        command.add_argument("--allow-local-heavy", action="store_true", help="authorize a heavy local operation")
    checkpoint.add_save_options(build)
    build.add_argument("targets", metavar="TARGET", nargs="*")
    check.add_argument("file", metavar="FILE.lean", type=Path, nargs="?",
                       help="elaborate a Lean file; pass Lean options after --")
    modes = check.add_mutually_exclusive_group()
    modes.add_argument("--module", metavar="MOD", action="extend", nargs="+", dest="modules")
    modes.add_argument("--lint", action="store_true")
    modes.add_argument("--test", action="store_true")
    modes.add_argument("--full", action="store_true")
    modes.add_argument("--against", metavar="PKG", help="scan source conflicts against a locked dependency")
    modes.add_argument("--simulation", metavar="PLAN.json", type=Path, help="verify a promotion in private workspaces")
    check.add_argument("--dry-run", action="store_true", help="preview a simulation without writes or Lean execution")
    run.register(commands)

    doctor = commands.add_parser("doctor", help="inspect local toolchain, configuration, pool and cache")
    project_options(doctor, profile=True)
    from qatlib.env.doctor import CACHE_VERIFICATION_HELP
    doctor.add_argument("--verify-cache", action="store_true", help=CACHE_VERIFICATION_HELP)
    retrieve = commands.add_parser("retrieve", help="search local Lean sources and pinned literature snapshots")
    retrieval = retrieve.add_subparsers(dest="action", required=True)
    query = retrieval.add_parser("query", help="read source candidates from an existing index")
    index = retrieval.add_parser("index", help="build or refresh an index without running Lean")
    for command in (query, index):
        project_options(command)
        command.add_argument("--db", type=Path, metavar="PATH", help="index path outside the source repositories")
    index.add_argument("--changed", action="store_true", help="refresh a compatible index incrementally")
    query.add_argument("text", nargs="*", metavar="TEXT", help="query words or a Lean declaration name")
    query.add_argument("--limit", type=int, default=10, metavar="N")
    query.add_argument("--cite", metavar="KEY", help="filter by BibTeX key")
    query.add_argument("--kind", help="filter by Lean declaration kind")
    query.add_argument("--repo", help="filter by source repository")
    query.add_argument("--map", type=Path, metavar="PATH", help="supplement results with a retrieval map")
    from qatlib._commands import literature

    literature.register(retrieval)
    from qatlib.retrieve import discovery
    discovery.register(retrieval, project_options)
    from qatlib.retrieve import objects
    objects.register(retrieval, project_options)

    pr = commands.add_parser("pr", help="read PR evidence for a specific head or conditionally merge")
    actions = pr.add_subparsers(dest="action", required=True)
    for verb in ("checks", "merge"):
        action = actions.add_parser(verb)
        action.add_argument("pr", metavar="PR_REF")
        action.add_argument("--repo", metavar="SLUG")
        action.add_argument("--forge", choices=("github", "gitea"))
        action.add_argument("--expect-head", metavar="FULL_SHA", required=verb == "merge")
        if verb == "merge":
            project_options(action)
            action.add_argument("--method", choices=("squash", "merge", "rebase"), default="merge")
            action.add_argument("--delete-branch", action="store_true")
        else:
            action.add_argument("--json", action="store_true", help="emit a JSON report")

    cache = commands.add_parser("cache", help="inspect or restore caches and publish from trusted CI")
    caches = cache.add_subparsers(dest="action", required=True)
    inspect = caches.add_parser("inspect", help="inspect a local cache and optionally probe public manifests")
    project_options(inspect)
    inspect.add_argument("--remote", action="store_true",
                         help="probe public manifests by anonymous GET; verify private R2 with an authorized read-only configuration")
    ready = caches.add_parser("ready", help="read a published cache baseline index")
    ready_input = ready.add_mutually_exclusive_group()
    ready_input.add_argument("--source", metavar="URL", help="anonymous HTTPS ready.json (or QATLIB_CACHE_READY_URL)")
    ready_input.add_argument("--file", metavar="PATH", type=Path, help="local index (defaults to ./ready.json)")
    ready.add_argument("--json", action="store_true", help="emit the index and compatible recommendation")
    mathlib = caches.add_parser("get-mathlib", help="restore one locked Mathlib module and its imports")
    project_options(mathlib, profile=True, managed=True)
    from qatlib.env.github_transport import add_options
    add_options(mathlib)
    mathlib.add_argument("module", metavar="Mathlib.MODULE", help="one dotted Mathlib module name")
    focused = caches.add_parser("get-qatlib", help="restore exact Qatlib modules with Lake, without compiling them")
    project_options(focused, profile=True, managed=True)
    add_options(focused)
    focused.add_argument("modules", metavar="Qatlib.MODULE", nargs="*")
    focused.add_argument("--project-inputs", action="store_true",
                         help="select the combined signed closure of all local Lean sources and static probes")
    focused.add_argument("--receipt", type=Path, help="signed Qatlib verification receipt")
    focused.add_argument("--signature", type=Path, help="detached Ed25519 signature for the receipt")
    focused.add_argument("--trusted-key", type=Path, help="absolute path of an independently trusted public key")
    focused.add_argument("--plan-from", type=Path,
                         help="verify a local full mapping and report the project selection without retrieval")
    focused.add_argument("--with-mathlib", action="store_true",
                         help="allow Mathlib's pinned cache client to bootstrap and restore imported Mathlib roots")
    restore = caches.add_parser("restore-docs", help="restore a trusted HTML or analysis snapshot")
    project_options(restore)
    selector = restore.add_mutually_exclusive_group(required=True)
    selector.add_argument("--snapshot", metavar="ID")
    selector.add_argument("--config", metavar="TOML", type=Path)
    restore.add_argument("--to", "--output", required=True, metavar="DIR", type=Path)
    restore.add_argument("--source", "--base-url", metavar="URL")
    restore.add_argument("--manifest", metavar="PATH", type=Path)
    restore.add_argument("--latest", action="store_true", help="restore an analysis baseline for incremental rebuild")
    restore.add_argument("--dry-run", action="store_true", help="check metadata without writing or extracting")
    preheat = caches.add_parser("preheat-docs", help="precompute and optionally publish doc-gen4 snapshots")
    project_options(preheat)
    preheat.add_argument("--config", metavar="TOML", type=Path, required=True)
    preheat.add_argument("--source", "--base-url", metavar="URL", help="public base URL paired with the bucket")
    preheat.add_argument("--bucket", help="R2 bucket at QATLIB_R2_ENDPOINT")
    preheat.add_argument("--credential-scope", help="package scope used for R2 credential lookup")
    preheat.add_argument("--advance-latest", metavar="PREVIOUS",
                         help="advance the analysis pointer from a fingerprint or 'missing'")
    preheat.add_argument("--cold", action="store_true", help="build without a compatible baseline")
    preheat.add_argument("--local-only", action="store_true", help="retain an exact candidate in QATLIB_HOME")
    preheat.add_argument("--dry-run", action="store_true", help="compute identity without executing or contacting R2")
    publish = caches.add_parser("publish", help="publish a verified revision from protected CI")
    project_options(publish, profile=True)
    publish.add_argument("--expect-head", metavar="FULL_SHA", required=True)

    docs = commands.add_parser("docs", help="read the packaged handbook or locate the agent skill")
    docs.add_argument("topic", nargs="?", metavar="TOPIC")
    mode = docs.add_mutually_exclusive_group()
    mode.add_argument("--list", action="store_true")
    mode.add_argument("--path", action="store_true")
    mode.add_argument("--skill-path", nargs="?", const="qatlib", metavar="NAME")
    docs.add_argument("--lang", choices=("zh", "en"), default="zh")
    docs.add_argument("--json", action="store_true", help="emit a JSON report")

    from qatlib._commands import skills

    skills.register(commands)
    return parser


def _project(args):
    path = (args.project or Path.cwd()).expanduser().resolve()
    if not path.is_dir():
        raise UsageError(f"project directory does not exist: {path}")
    return path


def _dispatch(args, lean_args, stages):
    if args.command == "runner":
        from qatlib._commands import runner

        return runner.run(args)
    if args.command == "init":
        from qatlib._commands import init

        return init.run(args)
    if args.command == "skills":
        from qatlib._commands import skills

        return skills.run(args)
    if args.command == "docs":
        from qatlib._commands import docs

        result, text = docs.run(args)
        return 0, result, text
    if args.command == "pr":
        from qatlib._commands import remote

        result = remote.pull_request(args)
        return int(result.get("branch", {}).get("status") == "deletion_failed"), result, None
    if args.command == "cache" and args.action == "ready":
        from qatlib._commands import remote

        return remote.cache_ready(args, os.environ)

    if args.command == "check" and args.simulation:
        from qatlib._commands import workspace

        return workspace.simulation(args)

    if args.command == "retrieve" and args.action == "literature":
        from qatlib._commands import literature

        return literature.run(args)
    project = _project(args)
    if args.command == "retrieve":
        from qatlib._commands import retrieve

        result, text = retrieve.run(args, project)
        return 0, result, text

    env = dict(os.environ)
    if profile := getattr(args, "profile", None):
        env["QATLIB_PROFILE"] = profile
    if args.command == "run":
        from qatlib._commands import run

        return run.execute(args, project, env, lean_args), None, None
    if args.command == "cache":
        from qatlib._commands import remote

        return remote.cache(args, project, env)

    from qatlib._commands import workspace
    from qatlib.project.git import source_scope

    if args.command == "prepare":
        if args.hook:
            from qatlib.env.prepare import hook_deadline, hook_policy

            env, args.offline = hook_policy(project, env, args.offline)
            env["QATLIB_STAGE_DEADLINE"] = str(hook_deadline(env))
        if args.offline and args.install_toolchain:
            raise UsageError("offline preparation conflicts with --install-toolchain")

    with source_scope(project, env, getattr(args, "source", None)):
        if args.command == "doctor":
            code, result = workspace.inspect(project, env, verify_cache=args.verify_cache)
        else:
            with admission.waiting(args.wait_admission):
                result = workspace.managed(args, project, env, lean_args, stages)
            code = int(result["status"] == "failed")
    return code, result, None


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    parser = _parser()
    if not arguments:
        parser.print_help()
        return 0
    if arguments in (["-V"], ["--version"]):
        print(f"qatlib {distribution_version()}")
        return 0

    initial = arguments[:arguments.index("--")] if "--" in arguments else arguments
    as_json = ("--json" in initial and initial[:1] != ["run"]
               and arguments[:3] != ["retrieve", "literature", "serve-mcp"])
    passthrough = []
    if arguments[0] in {"check", "run"} or arguments[:2] == ["retrieve", "query"]:
        if len(initial) < len(arguments):
            passthrough = arguments[len(initial) + 1:]
            arguments = initial
    command = " ".join(arguments[:2] if arguments[0] in {"pr", "cache", "retrieve", "skills", "runner"}
                       and len(arguments) > 1 and not arguments[1].startswith("-") else arguments[:1])
    if arguments[0] == "runner" and command not in {
        "runner doctor", "runner maintain", "runner render", "runner preflight",
    }:
        command = "runner"
    if arguments[:2] == ["retrieve", "literature"] and len(arguments) > 2 and not arguments[2].startswith("-"):
        command += " " + arguments[2]
    stages = {}
    try:
        args = parser.parse_args(arguments)
        if args.command == "check":
            count = sum(bool(v) for v in (args.file, args.modules, args.lint, args.test, args.full, args.against,
                                         args.simulation))
            if count != 1 or passthrough and not args.file:
                raise UsageError("select one check mode; options after -- require FILE.lean")
            if args.simulation and (args.project is not None or args.profile is not None or args.no_prepare):
                raise UsageError("--simulation conflicts with -C, --profile and --no-prepare")
            if args.dry_run and not args.simulation:
                raise UsageError("--dry-run requires --simulation")
            if args.full:
                stages.update(dict.fromkeys(("build", "lint", "test"), "skipped"))
        elif args.command == "retrieve" and args.action == "query":
            args.text.extend(passthrough)
        elif args.command == "run" and (not passthrough or not passthrough[0]):
            raise UsageError("run requires -- PROGRAM [ARG...]")
        elif args.command == "prepare" and args.offline and args.install_toolchain:
            raise UsageError("--offline conflicts with --install-toolchain")

        from qatlib.env.runner_maintenance import job_scope

        uses_runner_storage = args.command in {"prepare", "build", "check", "run", "cache"} and (
            args.command != "cache" or args.action != "ready"
        )
        with (diagnostics.json_output(getattr(args, "json", False)),
              job_scope(os.environ) if uses_runner_storage else nullcontext()):
            code, result, text = _dispatch(args, passthrough, stages)
        if args.command == "run":
            return code
        if args.command == "retrieve" and args.action == "literature" and args.literature_action == "serve-mcp":
            return code
        if args.command == "check" and args.simulation:
            text()
            return code
        return emit(command, code, result, as_json=args.json, text=text)
    except (OSError, ValueError, KeyError, RuntimeError, sqlite3.Error, subprocess.SubprocessError,
            supervisor.ProcessCancelled) as error:
        code, category = failure(error)
        detail = str(error)
        if initial[:1] == ["runner"]:
            detail = "invalid_arguments" if code == 2 else category
        elif initial[:1] == ["run"]:
            if isinstance(error, subprocess.TimeoutExpired):
                detail = "managed command exceeded its deadline"
            elif isinstance(error, supervisor.ProcessCancelled):
                detail = f"managed command cancelled by signal {error.signum}"
        if code == 2 and not as_json:
            selected = error.parser if isinstance(error, ParseError) else parser
            selected.print_usage(sys.stderr)
            selected.exit(2, f"{selected.prog}: error: {detail}\n")
        fields = dict(getattr(error, "result_fields", {}))
        fields.setdefault("retryable", code == 75)
        admission.report(code, category, detail, **fields)
        if as_json:
            emit(command, code, {"status": "error", "category": category, "detail": detail,
                                 "stages": stages, **fields}, as_json=True)
        return code
