"""CLI entry points for versioned literature artifacts."""

from pathlib import Path
import sys


def register(retrieval):
    literature = retrieval.add_parser("literature", help="query or export a pinned literature snapshot")
    actions = literature.add_subparsers(dest="literature_action", required=True)
    queries = (("lookup", "resolve a paper and optionally select an arXiv revision"),
               ("search", "find lexical Lean interface candidates"),
               ("audit", "read recorded errata for an exact arXiv revision"))
    for action, help_text in (*queries, ("serve-mcp", "serve the read-only queries over stdio MCP")):
        parser = actions.add_parser(action, help=help_text)
        parser.add_argument("--snapshot", type=Path, required=True, metavar="DIR", help="local snapshot directory")
        parser.add_argument("--snapshot-id", required=True, metavar="SHA256", help="independently trusted snapshot ID")
        if action == "serve-mcp":
            parser.set_defaults(json=False)
            continue
        parser.add_argument("--json", action="store_true", help="emit a JSON report")
        parser.add_argument("--limit", type=int, metavar="N", help="cap each result list (1–100, default 10)")
        if action == "search":
            parser.add_argument("text", nargs="?", help="words or a full Lean declaration name")
            parser.add_argument("--concept", help="exact concept tag")
            parser.add_argument("--oracle", help="exact oracle tag")
            parser.add_argument("--resource-field", help="exact resource field tag")
        else:
            parser.add_argument("identifier", help="arXiv ID or URL, DOI, or paper alias")
            parser.add_argument("--version", help="exact arXiv revision, such as v3")
            if action == "audit":
                parser.add_argument("--locator", help="locator within the selected revision, such as 'Eq. (7)'")

    export = actions.add_parser("export", help="atomically install a snapshot from approved curation JSON")
    export.add_argument("curation", type=Path, metavar="CURATION.json")
    export.add_argument("--curation-sha256", required=True, metavar="SHA256", help="SHA-256 of the approved input bytes")
    export.add_argument("--to", type=Path, required=True, metavar="DIR", help="new destination in an existing parent")
    export.add_argument("--json", action="store_true", help="emit a JSON report")


def run(args):
    action = args.literature_action
    if action == "export":
        manifest = _export(args)
        return 0, {**manifest, "path": str(args.to)}, None

    from qatlib.retrieve.literature import load_snapshot

    snapshot = load_snapshot(args.snapshot, snapshot_id=args.snapshot_id)
    if action == "serve-mcp":
        from qatlib.retrieve.literature_mcp import serve

        serve(snapshot, sys.stdin.buffer, sys.stdout.buffer)
        return 0, {}, None

    from qatlib.retrieve.literature_query import QUERY_FIELDS, execute

    query = {key: value for key in (*QUERY_FIELDS[action], "limit") if (value := getattr(args, key)) is not None}
    return 0, execute(snapshot, action, query), None


def _export(args):
    import signal
    import threading

    from qatlib.env.supervisor import ProcessCancelled
    from qatlib.retrieve.literature import export_snapshot

    def cancel(signum, _frame):
        # Let the staging directory unwind before the command reports cancellation.
        raise ProcessCancelled(signum, "retrieve literature export")

    handlers = {}
    try:
        if threading.current_thread() is threading.main_thread():
            for signum in (signal.SIGINT, signal.SIGTERM):
                handlers[signum] = signal.signal(signum, cancel)
        return export_snapshot(args.curation, args.to, curation_sha256=args.curation_sha256)
    finally:
        for signum, handler in handlers.items():
            signal.signal(signum, handler)
