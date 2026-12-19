"""Create a new Lean project or attach Qatlib Tools to an existing one."""
from contextlib import redirect_stdout
from pathlib import Path
import subprocess
import sys

from qatlib._commands.result import UsageError, failure
from qatlib.env import supervisor


def register(commands):
    parser = commands.add_parser("init", help=__doc__)
    parser.add_argument("directory", nargs="?", type=Path, default=Path("."), metavar="DIR")
    parser.add_argument("--name", metavar="NAME", help="Lean project name (default: directory name)")
    parser.add_argument("--preset", choices=("qatlib", "minimal"), help="project preset (default for new projects: qatlib)")
    parser.add_argument("--prepare", action="store_true", help="install the locked Lean release if needed, prepare, and check an import")
    parser.add_argument("--dry-run", action="store_true", help="preview without writes, locks, or network access")
    parser.add_argument("--non-interactive", action="store_true", help="use only command-line options")
    parser.add_argument("--json", action="store_true", help="emit a JSON report")


def run(args):
    from qatlib.init import interaction
    from qatlib.init.apply import apply
    from qatlib.init.plan import build_plan

    report = {"planned_writes": [], "writes": []}
    code = 0
    try:
        interactive = interaction.enabled(args)
        if interactive:
            interaction.configure(args)
        plan = build_plan(args.directory, name=args.name, preset=args.preset, prepare=args.prepare)
        report = plan.report()
        if interactive:
            interaction.describe_project(report)
        if interactive and not args.prepare and not plan.conflicts:
            answer = interaction.prompt("Install tools if needed, prepare, and check an import? [no/yes]: ", ("no", "yes"))
            if answer == "yes":
                plan = build_plan(args.directory, name=args.name, preset=args.preset, prepare=True)
                report = plan.report()
        if plan.conflicts:
            code = 0 if args.dry_run else 1
            report.update(status="patch_required", category="patch_required", detail=plan.conflicts[0]["message"])
        elif args.dry_run:
            report["status"] = "planned"
        else:
            if interactive and report["planned_writes"]:
                interaction.confirm(report)
            if not args.json and report["planned_writes"]:
                print(f"qatlib: applying {plan.mode} plan in {plan.target}", file=sys.stderr)
            apply(plan, report)
            if plan.prepare:
                from qatlib.init.prepare import run as prepare_project

                if not args.json:
                    print("qatlib: preparing locked dependencies and checking a Lean import", file=sys.stderr)
                    prepare_project(plan, report)
                else:
                    with redirect_stdout(sys.stderr):
                        prepare_project(plan, report)
            report["status"] = "ok"
    except (interaction.Cancelled, KeyboardInterrupt, EOFError):
        code = 130
        report.update(status="cancelled", category="cancelled", detail="initialization cancelled")
    except UsageError:
        raise
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError,
            supervisor.ProcessCancelled) as error:
        code, category = failure(error)
        report.update(status="cancelled" if category == "cancelled" else "error",
                      category=category, detail=str(error))
        if report.get("prepare_result", {}).get("status") == "failed":
            report["detail"] += ". Run qatlib prepare in the project to retry."
    return code, report, lambda: _print(report)


def _print(report):
    if "mode" in report:
        print(f"{report['mode']} {report['target']} ({report['preset']})")
    if report["status"] == "planned":
        for item in report["planned_writes"]:
            print(f"  {item['operation']} {item['path']} ({item['purpose']})")
    for patch in report.get("patches", []):
        print(patch["diff"], end="")
    stream = sys.stdout if report["status"] == "patch_required" else sys.stderr
    conflicts = report.get("conflicts", [])
    if conflicts:
        for conflict in conflicts:
            print(conflict["message"], file=stream)
    elif "detail" in report:
        print(report["detail"], file=stream)
    if report.get("smoke_result", {}).get("status") == "passed":
        print(f"Verified import {report['smoke_result']['module']}.")
    for item in report["writes"]:
        print(f"  {item['operation']} {item['path']}")
    if recovery := report.get("recovery"):
        print("Review partial writes at " + recovery.get("receipt_file", ", ".join(recovery["paths"])),
              file=sys.stderr)
