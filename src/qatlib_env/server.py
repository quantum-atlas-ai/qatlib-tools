"""Compatibility import and module entry point for the moved Lean LSP service."""
from __future__ import annotations

import sys

from qatlib_lsp import server as _implementation

if __name__ == "__main__":
    raise SystemExit(_implementation.main(prog="qatlib-env server"))

# Preserve existing imports (including callers patching server attributes)
# rather than copying implementation state into a second module.
sys.modules[__name__] = _implementation
