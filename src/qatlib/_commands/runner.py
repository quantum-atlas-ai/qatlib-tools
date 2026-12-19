"""CLI for Runner status, maintenance, deployment and preflight."""
from pathlib import Path

from qatlib.env import runner_maintenance, runner_ops, runner_preflight
from qatlib.env.ci_phase import positive_seconds


def register(commands):
    runner = commands.add_parser("runner", help="inspect, maintain and render managed Runners")
    actions = runner.add_subparsers(dest="action", required=True)
    doctor = actions.add_parser("doctor", help="read a recent Runner status snapshot")
    doctor.add_argument("--snapshot", type=Path, required=True, metavar="FILE")
    doctor.add_argument("--max-age", type=positive_seconds, default=14400, metavar="SEC",
                        help="maximum snapshot age in seconds (default: 14400)")
    maintain = actions.add_parser("maintain", help="plan or apply bounded cache retention as the Runner UID")
    maintain.add_argument("--config", type=Path, required=True, metavar="FILE")
    maintain.add_argument("--apply", action="store_true", help="apply retention and publish status (default: plan)")
    render = actions.add_parser("render", help="stage systemd deployment files in a new directory")
    render.add_argument("--config", type=Path, required=True, metavar="FILE")
    render.add_argument("--installed-config", metavar="PATH",
                        help="absolute config path for the installed maintenance service (default: staged config)")
    render.add_argument("--output", type=Path, required=True, metavar="DIR")
    for action in (doctor, maintain, render):
        action.add_argument("--json", action="store_true", help="emit a JSON report")
    preflight = actions.add_parser("preflight", help="check capacity and tools in the current job")
    runner_preflight.add_options(preflight)


def run(args):
    formatter = None
    try:
        if args.action == "doctor":
            code, data = runner_ops.doctor(args.snapshot, args.max_age)
        elif args.action == "maintain":
            code, data = runner_maintenance.maintain(args.config, args.apply)
        elif args.action == "render":
            code, data = 0, runner_ops.render(args.config, args.output, installed_config=args.installed_config)
        else:
            data = runner_preflight.collect_options(args)
            code = int(bool(data["blockers"]))
            formatter = lambda: print(runner_preflight.summary(data))
    except runner_ops.RunnerError as error:
        code, data = error.exit_code, {"schema_version": 1, "reasons": [str(error)]}
    except (FileExistsError, FileNotFoundError, NotADirectoryError, PermissionError):
        code, data = 2, {"schema_version": 1, "reasons": ["invalid_path"]}
    except (OSError, ValueError, RuntimeError):
        code, data = 1, {"schema_version": 1, "reasons": ["io_failed"]}
    if code and data.get("reasons"):
        data["category"] = data["detail"] = data["reasons"][0]
    return code, data, formatter
