"""Coordinate PR operations and cache inspection, restore and publication."""
import os
from functools import partial
from pathlib import Path
import re
from urllib.parse import urlsplit


def pull_request(args):
    from qatlib.forge import pr_evidence, pr_writes
    from qatlib.forge.repo_api import RepoAPI, RepoRef, auth_token

    if args.expect_head:
        pr_evidence.exact_sha(args.expect_head)
    host = os.environ.get("GITEA_HOST") if args.forge == "gitea" else None
    if args.pr.isascii() and args.pr.isdecimal():
        number = int(args.pr)
        if not args.repo:
            raise ValueError("a numeric PR reference requires --repo")
        if args.forge == "gitea" and not host and "://" not in args.repo:
            raise ValueError("set GITEA_HOST or provide a complete --repo URL")
        ref = RepoRef.parse(args.repo, platform=args.forge or "github", web_host=host)
    else:
        parsed = urlsplit(args.pr)
        match = re.fullmatch(r"/([^/]+/[^/]+)/(?:pull|pulls)/(\d+)/?", parsed.path)
        if parsed.scheme != "https" or not match or parsed.query or parsed.fragment:
            raise ValueError("provide an HTTPS pull request URL or its number with --repo")
        ref = RepoRef.parse(f"https://{parsed.netloc}/{match[1]}",
                            platform=args.forge or ("github" if parsed.hostname == "github.com" else "gitea"))
        number = int(match[2])
        if args.repo and RepoRef.parse(args.repo, platform=ref.platform, web_host=ref.web_host).key != ref.key:
            raise ValueError("--repo differs from the pull request URL")
    if number < 1:
        raise ValueError("PR number must be positive")
    api = RepoAPI(ref, token=auth_token(ref))
    if args.action == "checks":
        return pr_evidence.checks(api, number, expected_head=args.expect_head)
    head_branch = None
    if args.delete_branch:
        project = (args.project or Path.cwd()).expanduser().resolve(strict=True)
        if RepoRef.from_remote(project, platform=ref.platform, web_host=ref.web_host).key != ref.key:
            raise ValueError("branch deletion requires a matching local origin")
        head = api.pull_request(number)["head"]
        if (head.get("repo") or {}).get("full_name", "").casefold() != ref.slug.casefold():
            raise ValueError("branch deletion requires a pull request from the same repository")
        head_branch = head["ref"]
    result = pr_writes.merge(api, number, expected_head=args.expect_head, method=args.method)
    if head_branch:
        try:
            result["branch"] = pr_writes.delete_branch(api, head_branch, expected_sha=args.expect_head,
                                                       project=project)
        except (OSError, ValueError) as error:
            result["branch"] = {"status": "deletion_failed", "detail": str(error)}
    return result


def cache(args, project, env):
    from qatlib._commands.result import UsageError
    from qatlib.env import docs_snapshot, r2_cache

    if args.action == "inspect":
        result = r2_cache.inspect(project, remote=args.remote, env=env)
        code = r2_cache.inspect_exit_code(result)
        if code:
            result.update(category="remote_inspection", detail=next(
                (entry["hint"] for entry in result["manifests"].values() if "hint" in entry),
                "Anonymous public manifest probe failed."))
        return code, result, partial(r2_cache.print_inspection, result)
    if args.action == "get-qatlib":
        from qatlib.env.focused_cache import get_qatlib
        return 0, get_qatlib(args, project, env), None
    if args.action == "get-mathlib":
        return 0, get_mathlib(args, project, env), None
    if args.action == "publish":
        result = r2_cache.publish_ci(project, env, args.expect_head)
    elif args.action == "preheat-docs":
        spec = docs_snapshot.load_spec(project / args.config)
        source = args.source or env.get("QATLIB_DOCS_SOURCE")
        result = docs_snapshot.preheat(project, spec, env, base=source, bucket=args.bucket,
                                       credential_scope=args.credential_scope, advance=args.advance_latest,
                                       cold=args.cold, local_only=args.local_only, dry_run=args.dry_run)
    else:
        manifest = project / args.manifest if args.manifest is not None else None
        source = None if manifest is not None else args.source or env.get("QATLIB_DOCS_SOURCE")
        if args.config is not None:
            spec = docs_snapshot.load_spec(project / args.config)
            result = docs_snapshot.restore_configured(project, spec, args.to, base=source, manifest=manifest,
                                                      dry_run=args.dry_run, latest=args.latest)
        else:
            if args.latest:
                raise UsageError("--latest requires --config")
            result = docs_snapshot.restore(args.snapshot, args.to, source=source, manifest=manifest,
                                           dry_run=args.dry_run)
    if result["status"] == "miss":
        result["category"] = "snapshot_unavailable"
        return 69, result, None
    return 0, result, None


def cache_ready(args, env):
    from qatlib.env import ready_board
    from qatlib.env.admission import CacheError

    source = args.source or (env.get("QATLIB_CACHE_READY_URL") if args.file is None else None)
    try:
        board = ready_board.read(source=source) if source else ready_board.read(file=args.file or Path("ready.json"))
    except OSError as error:
        raise CacheError("cache-ready index unavailable") from error
    selected = ready_board.select_baseline(board)

    def display():
        print(f"{board['repository']} {board['ref']}")
        for entry in board["baselines"]:
            snapshot = entry["snapshot"]
            marker = "* " if entry == selected else "  "
            print(f"{marker}{snapshot['commit']}  {snapshot['platform']}/{snapshot['architecture']}  "
                  f"{', '.join(snapshot['targets'])}  {snapshot['published_at']}  {entry['snapshot_id']}")
        if selected is None:
            print("No baseline matches this host's platform and architecture.")

    return 0, {"status": "ok", "board": board, "recommended": selected}, display


def get_mathlib(args, project, env):
    from qatlib._commands.result import UsageError
    from qatlib.env import admission, budget, github_transport, prepare, toolchain, workspace
    from qatlib.project.git import source_scope

    if not budget.MATHLIB_MODULE.fullmatch(args.module):
        raise UsageError("specify one Mathlib module such as Mathlib.Init")
    if args.gh_proxy is not None:
        env = {**env, github_transport.KEY: args.gh_proxy}
    installed = toolchain.resolve_installed_toolchain(project, env)
    env = workspace.environment(project, base_env=installed.environment(env), create_cache=False)
    with source_scope(project, env), admission.waiting(args.wait_admission):
        return prepare.restore_mathlib_module(project, env, args.module)
