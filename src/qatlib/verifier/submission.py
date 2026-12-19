"""Submit a source group to the scoped checker inside a prepared verification image."""
import hashlib
import json
from pathlib import Path
import sys
import tomllib

from .check import check
from .queue import RequestError, encode_files


def run(job, snapshot, work):
    """Use the image's immutable release and keep submitted sources separate from Lake configuration."""
    if (snapshot / "revision").read_text().strip() != job["revision"]:
        raise ValueError("image snapshot does not match the submitted revision")
    files = job["files"]
    if hashlib.sha256(encode_files(files)).hexdigest() != job["digest"]:
        raise ValueError("submitted contents do not match their accepted digest")
    roots = set()
    modules = []
    libraries = [snapshot / ".lake/build/lib/lean",
                 *(snapshot / ".lake/packages").glob("*/.lake/build/lib/lean")]
    for name, contents in files.items():
        rel = Path(name)
        parts = rel.with_suffix("").parts
        root = parts[0]
        if root in {"Init", "Std", "Lean", "Lake"} or any(
            (lib / root).is_dir() or (lib / f"{root}.olean").is_file() for lib in libraries
        ):
            raise RequestError(400, f"Submitted module shadows an installed library: {name}")
        target = work / "src" / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(contents, encoding="utf-8")
        roots.add(root)
        modules.append(".".join(parts))
    (work / "lean-toolchain").write_bytes((snapshot / "lean-toolchain").read_bytes())
    package = tomllib.loads((snapshot / "lakefile.toml").read_text())["name"]
    config = ['name = "VerificationJob"', '[leanOptions]', 'autoImplicit = false', '[[require]]',
              'name = ' + json.dumps(package), 'path = ' + json.dumps(str(snapshot))]
    for root in sorted(roots):
        config.extend(['[[lean_lib]]', 'name = ' + json.dumps(root), 'srcDir = "src"'])
    (work / "lakefile.toml").write_text("\n".join(config) + "\n")
    assigned = Path("/assigned/Target.lean")
    consumers = [assigned] if assigned.is_file() else []
    return int(check(modules, consumers) != 0)


def main():
    try:
        return run(json.load(sys.stdin), Path("/snapshot"), Path.cwd())
    except RequestError as error:
        print(error, file=sys.stderr)
        return 1
    except (ValueError, KeyError, OSError) as error:
        print("Verification environment:", error, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
