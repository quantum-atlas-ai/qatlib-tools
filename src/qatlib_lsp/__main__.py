"""Standalone Lean LSP and authenticated remote verification commands."""
import sys
from . import server


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "remote-check":
        from .remote import main as remote_main
        return remote_main(args[1:])
    if args in (["--help"], ["-h"]):
        print("Remote queue verification: python -m qatlib_lsp remote-check --help")
    return server.main(args)


if __name__ == "__main__":
    raise SystemExit(main())
