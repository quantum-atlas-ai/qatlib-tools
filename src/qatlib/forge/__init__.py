"""Host-scoped GitHub and Gitea transport primitives."""

from qatlib.forge.repo_api import RepoAPI, RepoRef, RepoError
from qatlib.forge.ci_logs import Diagnostic, RangeLogReader, extract_diagnostics

__all__ = ["Diagnostic", "RangeLogReader", "RepoAPI", "RepoError", "RepoRef", "extract_diagnostics"]
