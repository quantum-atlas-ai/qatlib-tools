"""Compile and audit a submitted group inside its prepared Lake workspace."""
from __future__ import annotations

import argparse
from pathlib import Path
import re
import subprocess
import tempfile


def check(modules: list[str], consumers: list[Path]) -> int:
    modules = list(dict.fromkeys(modules))
    if not modules or any(not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)*", m)
                          for m in modules):
        raise ValueError("expected one or more dotted Lean module names")
    for path in consumers:
        if not path.is_file():
            raise ValueError(f"missing assigned consumer: {path}")

    # This workspace is prepared by the caller with a pinned, read-only dependency.
    # Ask Lake for each uploaded module, including files not imported by an entry point.
    build = subprocess.run(["lake", "build", *[f"+{m}:olean" for m in modules]])
    if build.returncode:
        return build.returncode

    names = [".".join(f"«{part}»" for part in mod.split(".")) for mod in modules]
    imports = "\n".join(f"import all {name}" for name in names)
    targets = ", ".join(f"`{name}" for name in names)
    harness = f"""module
import Lean
{imports}

open Lean in
#eval show CoreM Unit from do
  let env ← getEnv
  let targets : List Name := [{targets}]
  let allowed : List Name := [`propext, `Classical.choice, `Quot.sound]
  let mut modules : Nat := 0
  let mut checked : Nat := 0
  for name in env.header.moduleNames, data in env.header.moduleData do
    if targets.contains name then
      modules := modules + 1
      for decl in data.constNames do
        for axiomName in ← collectAxioms decl do
          unless allowed.contains axiomName do
            throwError "forbidden axiom {{axiomName}} in {{decl}}"
        checked := checked + 1
  unless modules == targets.length && checked != 0 do
    throwError "incomplete audit: saw {{modules}} modules and {{checked}} declarations"
  IO.println s!"AXIOM_AUDIT_OK modules={{modules}} declarations={{checked}}"
"""
    # Lake resolves the same manifest and imports for the build, audit and consumers.
    # A fresh process checks the complete admitted group with the project's axiom policy.
    with tempfile.TemporaryDirectory(dir=".lake", prefix="verify-") as directory:
        auditor = Path(directory) / "Audit.lean"
        auditor.write_text(harness, encoding="utf-8")
        for source in [auditor, *consumers]:
            result = subprocess.run(["lake", "--no-build", "lean", str(source), "--", "--trust=0"])
            if result.returncode:
                return result.returncode
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("modules", nargs="+", help="all submitted Lake module names")
    parser.add_argument("--consumer", type=Path, action="append", default=[],
                        help="trusted file checking an assigned theorem type (repeatable)")
    args = parser.parse_args()
    try:
        return check(args.modules, args.consumer)
    except (ValueError, OSError) as error:
        parser.exit(2, f"{error}\n")


if __name__ == "__main__":
    raise SystemExit(main())
