"""Read the optional, precompiled mathematical object index offline."""
from __future__ import annotations

import gzip
import hashlib
import json
from pathlib import Path
import re
import subprocess

from qatlib._errors import IndexUnavailable, QueryInputError

OWNER = re.compile(r"(?:unit|paper|module|retained)/[\w.']+")
MAX_SIZE = 64 * 1024 * 1024


def register(commands, options):
    parser = commands.add_parser("objects", help="find definitions and inspect compiled type, body and proof references")
    options(parser)
    parser.add_argument("text", nargs="+")
    parser.add_argument("--objects", required=True, type=Path, help="local object index directory")
    parser.add_argument("--owner", help="search the full types and notes in unit/ID or paper/ID")
    parser.add_argument("--kind", choices=["def", "abbrev", "inductive", "structure", "class",
                                             "opaque", "instance", "theorem"])
    parser.add_argument("--limit", type=int, default=5)


def read_payload(directory, name, expected):
    path = directory / (name + ".json.gz")
    if not path.resolve().is_relative_to(directory.resolve()):
        raise IndexUnavailable("Object data escapes its index directory")
    with gzip.open(path, "rb") as stream:
        raw = stream.read(MAX_SIZE + 1)
    if len(raw) > MAX_SIZE or hashlib.sha256(raw).hexdigest() != expected:
        raise IndexUnavailable(f"Object data differs from its manifest: {name}")
    return json.loads(raw)


def fragments(text):
    return re.findall(r"\w+", re.sub(r"([a-z])([A-Z])", r"\1 \2", text).replace("_", " ").casefold())


def rank(text, name, module, details=""):
    """Literal FQN, exact short name and matching word hits precede weaker module hits."""
    short = name.rsplit(".", 1)[-1]
    if text == name:
        return 10000
    if short.casefold() == text.casefold():
        return 9000
    tokens = set(fragments(text))
    words, prose, scope = (set(fragments(s)) for s in (short, details, module))
    if not tokens.intersection(words | prose) and text.casefold() not in name.casefold():
        return 0
    return (100 * int(text.casefold() in name.casefold()) + 8 * len(tokens & words)
            + 3 * len(tokens & prose) + len(tokens & scope))


def query(directory, revision, text, *, owner=None, kind=None, limit=5):
    if not (1 <= limit <= 50) or not 1 <= len(text.strip()) <= 512:
        raise QueryInputError("Provide a query of 1–512 characters and a limit of 1–50")
    if owner and not OWNER.fullmatch(owner):
        raise QueryInputError("Use a single owner such as unit/GateVocabulary")
    directory = Path(directory)
    try:
        index = json.loads((directory / "index.json").read_bytes())
        if (index["format"] != "qatlib.objects.v1" or index["namespace"] != "Qatlib"
                or not re.fullmatch("[0-9a-f]{40}", revision) or index["code"] != revision):
            raise IndexUnavailable("Object index does not match the locked library revision")
        opened = {}

        def load(key):
            if key not in opened:
                if not OWNER.fullmatch(key) or key not in index["owners"]:
                    raise IndexUnavailable(f"Unknown object owner {key}")
                payload = read_payload(directory, key, index["owners"][key]["sha256"])
                if (payload["owner"] != key or payload["code"] != revision
                        or payload["metadata"] != index["metadata"]):
                    raise IndexUnavailable("Object owner or version differs from its manifest")
                opened[key] = {r["fqn"]: r for r in payload["declarations"]}
            return opened[key]

        candidates = []
        if owner:
            rows = ((r["fqn"], r["kind"], owner, r["module"],
                     r["type"] + " " + r["note"]) for r in load(owner).values())
        else:
            if kind == "theorem":
                raise QueryInputError("For theorems use --owner or retrieve search")
            rows = ((n, k, o, m, "") for n, k, o, m, _ in
                    read_payload(directory, "names", index["names_sha256"]))
        for n, k, o, m, details in rows:
            if (kind and kind != k) or (k == "instance" and not kind and n != text):
                continue
            score = rank(text, n, m, details)
            if score:
                candidates.append((-score, n, o, k, m))
        results = []
        for _, n, o, k, m in sorted(candidates)[:limit]:
            row = load(o)[n]
            if (row["module"], row["kind"], row["owner"]) != (m, k, o):
                raise IndexUnavailable(f"Object directory entry disagrees with {o}")
            results.append({**row, "import": "import " + m, "applicability": "unchecked"})
        return {"code": revision, "metadata": index["metadata"], "results": results}
    except (OSError, EOFError, KeyError, TypeError, json.JSONDecodeError) as error:
        raise IndexUnavailable(f"Invalid object index: {error}") from error


def run(args, project):
    lock = project / "lake-manifest.json"
    if not lock.is_file():
        raise IndexUnavailable("Use a project with a pinned Qatlib dependency")
    rows = [x for x in json.loads(lock.read_bytes())["packages"] if x["name"] == "Qatlib"]
    if not rows:
        import tomllib
        if tomllib.loads((project / "lakefile.toml").read_text()).get("name") != "Qatlib":
            raise IndexUnavailable("No Qatlib dependency in project lock")
        revision = subprocess.check_output(["git", "-C", project, "rev-parse", "HEAD"], text=True).strip()
    elif len(rows) == 1:
        revision = rows[0]["rev"]
    else:
        raise IndexUnavailable("Multiple Qatlib dependency entries")
    result = query(args.objects, revision, " ".join(args.text), owner=args.owner, kind=args.kind, limit=args.limit)

    def show():
        print("Qatlib", revision)
        if not result["results"]:
            print("No indexed match in this scope.")
        for row in result["results"]:
            print(row["import"])
            print(row["kind"], row["fqn"], ":", row["type"])
            print(row["note"])
            print("Direct users by relation", {k: len(v) for k, v in row["used_by"].items()})
    return result, show
