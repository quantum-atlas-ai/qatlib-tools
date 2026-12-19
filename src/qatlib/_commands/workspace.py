"""Coordinate workspace preparation, validation and diagnostics."""
from pathlib import Path
import subprocess

from qatlib.env import admission, checkpoint, toolchain
from qatlib._commands.result import UsageError


def simulation(args):
    import json
    from qatlib.env.promotion import plan_simulation, run_simulation
    from qatlib.env.simulation import SimulationContext, SIMULATION_FAILURES, failed_preflight, planned_receipt

    context = SimulationContext(wait_admission=args.wait_admission, allow_local_heavy=args.allow_local_heavy)
    try:
        plan = plan_simulation(args.simulation, context)
        report = planned_receipt(plan) if args.dry_run else run_simulation(plan, context)
    except SIMULATION_FAILURES as error:
        report = failed_preflight(error)

    def show():
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return
        data = report["data"]
        print(f"Promotion simulation {report['status']} (exit {report['exit_code']})")
        if data.get("plan_digest"):
            print(f"Plan {data['plan_digest']}")
        if data.get("run_root"):
            print(f"Run directory {data['run_root']}")
        for stage in data["stages"]:
            print(f"  {stage['id']} {stage['status']}")
        if args.dry_run:
            for write in data["planned_writes"]:
                print(f"  {write['path']} ({write['purpose']})")
        for item in report["diagnostics"]:
            print(f"{item['category']}: {item['detail']}")

    return report["exit_code"], report, show


def managed(args, project, base_env, lean_args, stages):
    from qatlib.env import budget, prepare, workspace
    from qatlib.project.config import load_config
    from qatlib.project.inheritance import project_metadata

    file = None
    if args.command == "check":
        if not any((project / name).is_file() for name in ("lakefile.toml", "lakefile.lean")):
            raise UsageError("check requires a Lake project; select its root with -C PATH")
        if args.file:
            file = (project / args.file).resolve()
            if file.suffix != ".lean" or not file.is_file() or not file.is_relative_to(project):
                raise UsageError("check requires a .lean file inside the project")
    try:
        installed = toolchain.resolve_installed_toolchain(project, base_env)
    except toolchain.ToolchainMissing:
        if args.command != "prepare" or not args.install_toolchain or args.offline:
            raise
        try:
            toolchain.install(project, base_env, archive=None, digest=None)
        except (ValueError, OSError) as error:
            raise toolchain.ToolchainMissing(str(error)) from error
        installed = toolchain.resolve_installed_toolchain(project, base_env)
    cache = workspace.cache_directory(project, base_env)
    child_env = installed.environment({**base_env, "LAKE_CACHE_DIR": str(cache) if cache is not None else ""})
    env = workspace.environment(project, base_env=child_env,
                                create_cache=False, preserve_url_map=True)
    if args.command == "prepare":
        return prepare.prepare(project, env, offline=args.offline, hook=args.hook,
                               receipt_env=base_env)
    config = load_config(project, env)
    options = config.profile.get("lake_options", [])
    receipt = prepare.read_receipt(project, base_env)
    if receipt["status"] == "unsafe":
        raise admission.CacheError("redirected prepare receipt path")
    full = args.command == "check" and args.full
    targets = []
    if args.command == "build" or full:
        targets = (getattr(args, "targets", None) or config.profile.get("build_targets")
                   or project_metadata(project).get("targets", []))
    if any(not target or target.startswith("-") for target in targets):
            raise UsageError("build arguments must be Lake targets")
    if args.command == "check" and args.modules:
        from qatlib.lean.declarations import name_parts
        for module in args.modules:
            name_parts(module)
    verification = None
    warnings = []
    if full or (args.command == "check" and args.modules):
        from qatlib.env.validation import load_verification
        verification = load_verification(project, config)
    with budget.permission(args.allow_local_heavy, full_gate=full):
        if full or (args.command == "build" and not targets):
            budget.require_local_permission(full_gate=True, allowed=args.allow_local_heavy)
        if args.no_prepare:
            if not prepare._locked_dependencies(project):
                raise admission.CacheError("locked dependencies are unavailable; run qatlib prepare")
        else:
            prepare.prepare(project, env, account=False)

        def run(stage, command):
            stages[stage] = "failed"
            saving = checkpoint.save_options(args) if args.command == "build" else {}
            workspace.run(["lake", *options, *command], cwd=project, env=env, **saving)
            stages[stage] = "passed"

        def audit(modules=()):
            for command in verification.audit_commands(modules):
                stages["audit"] = "failed"
                if command[0] == "lake":
                    command = ["lake", *options, *command[1:]]
                workspace.run(command, cwd=project, env=env)
                stages["audit"] = "passed"

        if args.command == "build":
            run("build", ["build", *targets])
        elif file:
            run("lean", ["--no-build", "lean", str(file), *(["--", *lean_args] if lean_args else [])])
        elif args.modules:
            from qatlib.env.check_scoped_env_lint import main as check_modules
            run("modules", ["build", *args.modules])
            stages["env_lint"] = "failed"
            if check_modules(["--repo", str(project), *args.modules], env=env, lake_options=options):
                raise ValueError("scoped EnvLint failed")
            stages["env_lint"] = "passed"
            audit(args.modules)
        elif args.against:
            from qatlib.env import conflicts
            upstream = conflicts.dependency(project, args.against, None)
            revision = conflicts.verify_upstream(project, upstream, args.against, None, None)
            errors, counts = conflicts.check(project, upstream)
            stages["source_conflicts"] = "failed" if errors else "passed"
            return {"status": "failed" if errors else "ok", "basis": "source_heuristic",
                    "revision": revision, "conflicts": errors, "coverage": counts, "stages": stages}
        elif full:
            roots = [target.split(":", 1)[0].removeprefix("+") for target in targets]
            with workspace.admitted_gate(project, env, roots):
                run("build", ["build", *targets])
                run("lint", ["lint"])
                if verification.runs_test:
                    run("test", ["test"])
                audit()
                if not verification.runs_test and not verification.requires_audit:
                    warnings.append("No test driver or audit declared. This build has no project audit.")
        else:
            stage = "lint" if args.lint else "test"
            run(stage, [stage])
    result = {"status": "ok", "stages": stages, "prepare_receipt": receipt}
    if warnings:
        result["warnings"] = warnings
    return result


def inspect(project, env, *, verify_cache=False):
    from qatlib.env import budget, doctor, prepare, resources, workspace
    from qatlib.env.resource_summary import collect_resource_summary
    from qatlib.locations import pool_paths
    from qatlib.env.pool import Pool

    report = doctor.inspect(project, env, stop_on_missing_toolchain=True, verify_cache=verify_cache,
                            include_resource_summary=False)
    if report["toolchain"].get("status") == "missing":
        report["resource_summary"] = collect_resource_summary(project, env)
        report.update(category="toolchain_missing", detail=report["toolchain"]["detail"])
        admission.toolchain_failure(report["detail"])
        return 78, report
    report["host_capability"] = workspace.host_capability()
    effective = None
    try:
        effective = resources.resolve_config(project, env=env)
        config = effective.configuration
        report["config"] = {**effective.explain(), "profile": config.profile_name,
                            "inheritance": config.inheritance}
        pool = Pool(budget_mib=config.local_pool_mib, budget_cpu=config.local_pool_cpu,
                    state_dir=pool_paths(env)[2])
        report["pool"] = pool.status(read_only=True)
        report["prepare_receipt"] = prepare.read_receipt(project, env)
        if (project / "lake-manifest.json").is_file():
            if verify_cache:
                cache = report["cache"]
                plan_env = workspace.network_environment(project, effective.environment(env))
                plan_env["LAKE_CACHE_DIR"] = cache.get("path", "") if cache else ""
                plan = budget.estimate(project, env=plan_env)
                report["plan"] = {key: plan[key] for key in
                                  ("cold_or_rebuild_modules", "recommended_mode", "reasons") if key in plan}
            else:
                report["plan"] = {"status": "skipped", "detail": "Run doctor --verify-cache for a build estimate."}
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        report["config_error"] = str(error)
        report["status"] = "error"
    cache_path = (report.get("cache") or {}).get("resolved_path")
    report["resource_summary"] = collect_resource_summary(project, env, cache=Path(cache_path) if cache_path else None,
                                                          resolved=effective, pool_status=report.get("pool"))
    return int(report["status"] == "error"), report
