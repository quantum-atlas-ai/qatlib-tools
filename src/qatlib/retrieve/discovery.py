"""Subcommands for versioned metadata, offline discovery and explicit Lean checks."""
from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path
import re
import json

from .catalog import Catalog, build
from .comparison import compare, focus, signature

COMMANDS = {
    "catalog": "build a capability catalog from a versioned projection",
    "premises": "rank registered lemmas by the printed goal type",
    "search": "rank declarations and mathematical paths offline",
    "inspect": "look up a declaration, including type and value dependencies",
    "uses": "find actual consumers in inspected modules",
    "graph": "inspect compiled expressions for selected modules (runs Lean)",
    "goal": "try one theorem against a local goal (runs Lean)",
    "plan": "search a bounded sequence and replay a local proof (runs Lean)",
    "review": "audit the catalog for migration and reuse candidates",
    "browse": "open a read-only local browser for the same evidence",
}


def register(subcommands, project_options):
    for name, description in COMMANDS.items():
        p = subcommands.add_parser(name, help=description)
        project_options(p)
        p.add_argument("--db", type=Path, required=True, help="capability database outside repositories")
        if name == "catalog":
            p.add_argument("--input", type=Path, required=True, help="qatlib-capabilities/v1 JSON lines")
            p.add_argument("--changed", action="store_true")
        if name in {"goal", "plan", "search"}:
            p.add_argument("--exclude", action="append", default=[], help="exclude a module subtree from candidates")
        if name in {"inspect", "uses", "search", "review"}:
            p.add_argument("--limit", type=int, default=10)
        if name in {"inspect", "uses", "search"}:
            p.add_argument("--library", help="namespace, exact library key, or @installed for matching library locks")
        if name in {"inspect", "uses"}:
            p.add_argument("name")
            p.add_argument("--depth", type=int, default=1)
            p.add_argument("--edge", choices=("type", "proof", "value"))
        if name == "premises":
            p.add_argument("--library", required=True, help="one library key or unique namespace")
            p.add_argument("--view", choices=("words", "symbols", "topics"), default="symbols")
            p.add_argument("--cache", type=Path, help="create or reuse a snapshot-specific index outside Git")
            p.add_argument("--context", action="append", default=[], help="rank inside an import closure")
            p.add_argument("--suggest-imports", action="store_true",
                           help="also consider lemmas outside --context, sharing the same result limit")
            p.add_argument("--exclude", action="append", default=[], help="exclude a module subtree")
            p.add_argument("--limit", type=int, default=10)
            p.add_argument("text", nargs="+", metavar="TYPE")
        if name == "search":
            p.add_argument("text", nargs="*", metavar="TEXT")
            p.add_argument("--filter", action="append", default=[], help="current or previous module, mathematical path, representation, domain or Paper/Claim")
            p.add_argument("--children", help="list objects or operations below a mathematical path")
            p.add_argument("--offset", type=int, default=0, help="skip this many ranked candidates")
            p.add_argument("--private", action="store_true", help="include private source candidates")
        if name == "review":
            p.add_argument("--focus", action="append", help="compare exact names across versions (repeatable)")
        if name == "graph":
            p.add_argument("modules", nargs="+")
        if name in {"goal", "plan", "graph"}:
            p.add_argument("--timeout", type=int, default=120)
            p.add_argument("--runner", choices=("qatlib", "qatlib-env", "qatlib-lsp"), default="qatlib")
        if name in {"goal", "plan"}:
            p.add_argument("--file", type=Path, required=True, help="trusted Lean consumer containing qatlib_goal")
            p.add_argument("--using", action="append", default=[], help="exact candidate name (repeatable)")
            p.add_argument("--query", default="")
            p.add_argument("--branches", type=int, default=8)
            p.add_argument("--attempts", type=int, default=100)
        if name == "plan":
            p.add_argument("--steps", type=int, default=5)
        if name == "browse":
            p.add_argument("--port", type=int, default=8000)


def review(cat, limit):
    if not 1 <= limit <= 1000:
        raise ValueError("limit must be between 1 and 1000")
    graph, sizes, warnings = {}, Counter(), []
    for lib, name, raw in cat.db.execute("SELECT lib,module,data FROM modules"):
        row = json.loads(raw)
        graph[lib, name] = [(lib, m) for m in row["imports"] if m.startswith(name.split(".")[0] + ".")]
        if row["warning"] or not row["sha256"]:
            warnings.append(name)
    consumers = Counter(dict(cat.db.execute("SELECT dst,count(distinct src) FROM edges "
                                           "WHERE kind='proof' GROUP BY dst")))
    counts, groups = Counter(), defaultdict(list)
    numbered, specialized = [], []
    for ident, lib, name, module, raw in cat.db.execute("SELECT id,lib,fqn,module,data FROM inventory"):
        row = json.loads(raw)
        if row["evidence"] == "private" or cat._deprecated(lib, name):
            continue
        counts.update(row["paths"][:1])
        if re.match(r"^(?:part\d+_)?clause\d+", name.split(".")[-1], re.I):
            numbered.append(name)
        if ".Papers." in module and row["paths"]:
            specialized.append(ident)
        fingerprint = signature(row)
        if fingerprint:
            groups[lib, fingerprint].append(ident)
    pairs = [ids for ids in groups.values() if len(ids) > 1]
    for ids in pairs:
        ids.sort(key=lambda i: -consumers[i])
    pairs.sort(key=lambda ids: (-sum(consumers[i] for i in ids), -len(ids)))
    for key in graph:
        seen, todo = set(), [key]
        while todo:
            mod = todo.pop()
            if mod not in seen:
                seen.add(mod)
                todo.extend(graph.get(mod, []))
        sizes[key] = len(seen)
    return dict(**cat.coverage(), unit_counts=Counter(u["category"] for u in cat.meta["units"]),
                unresolved=warnings, path_sizes=counts, ambiguous_names=numbered, same_signature=len(pairs),
                candidates=[compare(cat, ids) for ids in pairs[:limit]],
                paper_candidates=[cat.detail(i) for i in sorted(specialized, key=lambda i: -consumers[i])[:limit]],
                import_closure=[dict(library=lib, module=m, modules=count)
                                for (lib, m), count in sizes.most_common(limit)])


def run(args, project):
    action = args.action
    if action == "catalog":
        return build(args.db, args.input, args.changed)
    if action == "browse":
        from .browser import serve
        return serve(args.db, project, args.port)
    with closing(Catalog(args.db, project, write=action == "graph")) as cat:
        if action == "premises":
            from .premises import recommend
            return recommend(cat, " ".join(args.text), args.library, view=args.view, limit=args.limit,
                             exclude=args.exclude, context=args.context, cache=args.cache,
                             suggest_imports=args.suggest_imports)
        if action == "search":
            if args.children:
                if args.text or args.filter or args.private or args.exclude or args.offset:
                    raise ValueError("use --children with a path and optional --library only")
                return cat.children(args.children, args.library)
            return cat.search(" ".join(args.text), args.limit, args.filter, args.library,
                              private=args.private, exclude=args.exclude, offset=args.offset)
        if action == "review":
            return focus(cat, args.focus, args.limit) if args.focus else review(cat, args.limit)
        from .replay import paths, references, solve
        if action in {"inspect", "uses"}:
            result = cat.search(args.name, args.limit, library=args.library, exact=True)
            for hit in result["results"]:
                hit["paths_to_declarations"] = paths(cat, hit["id"], args.depth, action == "uses",
                                                     args.edge, args.limit)
                hit["graph_coverage"] = "only inspected modules; no edge outside this scope is inferred"
            return result
        if action == "graph":
            return references(cat, args.modules, args.timeout, args.runner)
        return solve(cat, args.file, query=args.query, names=args.using, branches=args.branches, exclude=args.exclude,
                     steps=getattr(args, "steps", 1), attempts=args.attempts, timeout=args.timeout, runner=args.runner)


def show(result):
    """Render concise candidates while leaving complete evidence in --json."""
    print(f"{result['project']} · {result['snapshot'][:12]} · {result['inspected']} inspected declarations")
    for lib in result["libraries"]:
        print(f"  {lib['namespace']}@{lib['commit'][:10]}  {lib['availability']}")
    for warning in result["warnings"]:
        print(f"  ! {warning}")
    for old in result.get("migrations", []):
        print(f"  {old['old']} → {old['replacement']}  (since {old['since']})")
    if result.get("outcome") == "no-hit-in-scope":
        print("No match in this snapshot and filter scope.")
    for row in result["results"]:
        print()
        print(f"{row['fqn']}  [{row['availability']} · {row['evidence']}]")
        if row["paths"]:
            print("  " + "  /  ".join(row["paths"]))
        if row["consumer"]:
            print(row["consumer"].rstrip())
        elif row["import_command"]:
            print("  Recorded module: " + row["module"])
        print(row["statement"])
        print(row["source"])
        for ref in row["claims"]:
            print(f"  {ref['paper_id']} {', '.join(ref.get('claims', []))}  {ref['title']}")
        for relation in row.get("paths_to_declarations", []):
            steps = " → ".join(edge["kind"] for edge in relation["path"])
            print(f"  [{steps}] {relation['declaration']['fqn']}")
        if "graph_coverage" in row:
            print("  " + row["graph_coverage"])
    if "closed" in result:
        print(f"\n{result['status']} · {result.get('reason', '')}")
        if result["closed"]:
            print(result["proof"])
        else:
            for step in result["steps"]:
                print("  " + step["tactic"])
            for obligation in result.get("remaining", result.get("target") or []):
                print(obligation)
