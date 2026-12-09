"""Worktree-scoped Lean LSP service and single-file diagnostics.

The service owns the Lean session, daemon protocol and lifecycle. It uses
qatlib-env's common workspace identity and resource admission utilities; it
does not own the Lean build or proof-validation workflow.
"""
from .server import ServerError, ServerKey, check_file, main, server_key, status, stop

__all__ = ["ServerError", "ServerKey", "check_file", "main", "server_key", "status", "stop"]
