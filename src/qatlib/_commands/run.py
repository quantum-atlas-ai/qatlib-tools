"""Public arguments for supervised custom commands."""

import argparse
import os
from pathlib import Path

from qatlib._commands.result import UsageError
from qatlib.env import admission
from qatlib.project.lake import build_targets, command_index


def minimum_int(minimum):
    def parse(value):
        try:
            number = int(value)
        except ValueError:
            number = 0
        if number < minimum:
            raise argparse.ArgumentTypeError(f"expected an integer >= {minimum}")
        return number
    return parse


def positive_seconds(value):
    seconds = admission.wait_seconds(value)
    if seconds <= 0:
        raise argparse.ArgumentTypeError("expected a positive finite number of seconds")
    return seconds


def register(commands):
    description = "run a custom command under local admission and hard limits"
    run = commands.add_parser("run", help=description, description=description,
        usage="%(prog)s [-C DIR] [--profile PROFILE] [--cpu N] [--memory-mib MIB]\n"
              "                  [--timeout SEC] [--wait-admission SEC] -- PROGRAM [ARG...]")
    run.add_argument("-C", "--project", type=Path, metavar="DIR", help="project and command directory (default: cwd)")
    run.add_argument("--profile", help="named profile from qatlib.toml")
    run.add_argument("--cpu", type=minimum_int(1), default=1, metavar="N", help="aggregate CPU limit (default: 1)")
    run.add_argument("--memory-mib", type=minimum_int(2048), default=4096, metavar="MIB",
                     help="aggregate memory limit, at least 2048 MiB (default: 4096)")
    run.add_argument("--timeout", type=positive_seconds, default=300.0, metavar="SEC",
                     help="execution deadline in seconds (default: 300)")
    admission.add_wait_option(run)


def execute(args, project, env, argv):
    from qatlib.env import workspace

    if Path(argv[0]).stem.casefold() == "lake":
        index = command_index(argv)
        verb = argv[index] if index < len(argv) else None
        if verb == "build" and not build_targets(argv[index + 1:]):
            raise UsageError("use qatlib build for lake build without targets")
        if verb in {"lint", "test"}:
            raise UsageError(f"use qatlib check --{verb} for lake {verb}")
    with admission.waiting(args.wait_admission):
        result = workspace.run_bounded(argv, project, env, cpu=args.cpu, memory_mib=args.memory_mib,
                                       timeout=args.timeout)
    if os.name == "nt":
        # Python 3.12's SystemExit expects a signed C long on Windows.
        # Keep the original DWORD bits when the console entry point exits.
        from ctypes import c_int32
        return c_int32(result.returncode).value
    return 128 - result.returncode if result.returncode < 0 else result.returncode
