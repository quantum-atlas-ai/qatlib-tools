"""Public retrieval commands for the local SQLite index."""
from functools import partial

from qatlib._commands.result import UsageError
from qatlib.retrieve.index import build_index, print_query, query


def run(args, project):
    if not (project / "lakefile.toml").is_file():
        raise UsageError("retrieve requires a Lake TOML project; select its root with -C PATH")
    if args.action == "objects":
        from qatlib.retrieve import objects
        return objects.run(args, project)
    from qatlib.retrieve import discovery
    if args.action in discovery.COMMANDS:
        result = discovery.run(args, project)
        return result, partial(discovery.show, result) if "results" in result else None
    if args.action == "index":
        return build_index(project, args.db, changed=args.changed), None
    text = " ".join(args.text)
    if not text and not args.cite:
        raise UsageError("provide query words or --cite KEY")
    result = query(text, project, args.db, limit=args.limit, cite=args.cite,
                   kind=args.kind, repo=args.repo, map_path=args.map)
    return result, partial(print_query, result)
