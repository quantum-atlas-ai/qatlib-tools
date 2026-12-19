"""Line-oriented init prompts for an interactive terminal."""
import os
import sys


class Cancelled(Exception):
    pass


def enabled(args):
    return (not (args.non_interactive or args.json or args.dry_run)
            and sys.stdin.isatty() and sys.stdout.isatty())


def prompt(label, choices):
    while True:
        answer = input(label).strip().casefold() or choices[0]
        if answer in choices:
            return answer
        if answer == "cancel":
            raise Cancelled
        print("Choose " + " or ".join(choices) + ", or type cancel.")


def configure(args):
    from qatlib._commands.result import UsageError
    from .plan import entries, mode_for, package_name, target_path

    target = target_path(args.directory)
    mode = mode_for(target, entries(target))
    heading = f"{'Create a Lean project' if mode == 'create' else 'Adopt the Lake project'} in {target}"
    print(f"\033[1;36m{heading}\033[0m" if "NO_COLOR" not in os.environ and os.environ.get("TERM") != "dumb"
          else heading)
    if mode == "create":
        if args.preset is None:
            print("qatlib includes the Qatlib mathematics library. minimal uses Lean Core.")
            args.preset = prompt("Preset [qatlib/minimal, default qatlib]: ", ("qatlib", "minimal"))
        if args.name is None:
            try:
                default = package_name(target.name)
            except UsageError:
                default = None
            while True:
                value = input(f"Project name [{default}]: " if default else "Project name: ").strip()
                if value.casefold() == "cancel":
                    raise Cancelled
                try:
                    args.name = package_name(value or default or "")
                except UsageError as error:
                    print(error)
                else:
                    break


def describe_project(report):
    if report["qatlib_revision"]:
        print("Qatlib pin " + report["qatlib_revision"])
    if report["config_sources"]:
        print("Current configuration " + ", ".join(report["config_sources"]))


def confirm(report):
    for write in report["planned_writes"]:
        print(f"  {write['operation']} {write['path']} ({write['purpose']})")
    if prompt("Apply this plan? [no/yes]: ", ("no", "yes")) == "no":
        raise Cancelled
