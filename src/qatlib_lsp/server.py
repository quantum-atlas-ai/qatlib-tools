"""Compatibility import for the persistent Lean LSP server."""
from qatlib._compat import redirect

redirect(__name__, "qatlib.env.server")
