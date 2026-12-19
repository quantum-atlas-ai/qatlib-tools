"""Compatibility imports share state with the current implementation."""
from importlib import import_module

import pytest


@pytest.mark.parametrize(("legacy", "current"), [
    ("qatlib_env.__main__", "qatlib.env.__main__"),
    ("qatlib_env.budget", "qatlib.env.budget"),
    ("qatlib_env.check_scoped_env_lint", "qatlib.env.check_scoped_env_lint"),
    ("qatlib_env.ci", "qatlib.env.ci"),
    ("qatlib_env.config", "qatlib.project.config"),
    ("qatlib_env.git_identity", "qatlib.project.git_identity"),
    ("qatlib_env.locations", "qatlib.locations"),
    ("qatlib_env.pool", "qatlib.env.pool"),
    ("qatlib_env.prepare", "qatlib.env.prepare"),
    ("qatlib_env.r2_cache", "qatlib.env.r2_cache"),
    ("qatlib_env.resources", "qatlib.env.resources"),
    ("qatlib_env.smoke", "qatlib.env.smoke"),
    ("qatlib_env.supervisor", "qatlib.env.supervisor"),
    ("qatlib_env.trash", "qatlib.env.trash"),
    ("qatlib_env.workspace", "qatlib.env.workspace"),
    ("qatlib_forge.cli", "qatlib.forge.cli"),
    ("qatlib_forge.repo_api", "qatlib.forge.repo_api"),
    ("qatlib_search.doc_references", "qatlib.lean.doc_references"),
    ("qatlib_search.lean_declarations", "qatlib.lean.declarations"),
    ("qatlib_search.lean_doc_source", "qatlib.lean.doc_source"),
    ("qatlib_search.lean_source", "qatlib.lean.source"),
    ("qatlib_search.paths", "qatlib.project.paths"),
    ("qatlib_search.promotion", "qatlib.lean.promotion"),
    ("qatlib_search.promotion_closure", "qatlib.lean.promotion_closure"),
    ("qatlib_search.retrieve", "qatlib.retrieve.index"),
])
def test_downstream_consumers_observe_the_current_module(legacy, current):
    assert import_module(legacy) is import_module(current)


def test_forge_error_and_repository_types_are_shared():
    from qatlib_forge import RepoError, RepoRef
    from qatlib.project import repo_ref

    assert RepoError is repo_ref.RepoError
    assert RepoRef is repo_ref.RepoRef
