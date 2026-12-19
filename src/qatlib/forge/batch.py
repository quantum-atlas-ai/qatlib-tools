"""Verify evidence for an ordered batch without modifying a forge or Git ref."""
from __future__ import annotations

from dataclasses import dataclass
import re

SCHEMA = "qatlib.merge-batch/v1"


@dataclass(frozen=True)
class Candidate:
    number: int
    head: str


@dataclass(frozen=True)
class BatchIdentity:
    repository: str
    target_ref: str
    base: str
    candidates: tuple[Candidate, ...]
    policy_sha256: str


@dataclass(frozen=True)
class GateReceipt:
    """Evidence resolved by a trusted caller from the CI run, not the manifest."""
    batch: BatchIdentity
    commit: str
    tree: str
    gates: frozenset[str]
    conclusion: str


def _fields(value, expected):
    if not isinstance(value, dict) or set(value) != set(expected.split()):
        raise ValueError("invalid merge batch fields")


def _match(value, pattern, name):
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise ValueError(f"invalid merge batch {name}")
    return value


def _read_manifest(manifest):
    _fields(manifest, "schema repository target_ref base candidates policy_sha256 tested_commit tested_tree run_id")
    if manifest["schema"] != SCHEMA:
        raise ValueError("unsupported merge batch schema")
    repository = _match(manifest["repository"], r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", "repository")
    target = _match(manifest["target_ref"], r"refs/heads/[A-Za-z0-9./_-]+", "target ref")
    base = _match(manifest["base"], r"[0-9a-f]{40}|[0-9a-f]{64}", "base")
    git_id = rf"[0-9a-f]{{{len(base)}}}"
    commit = _match(manifest["tested_commit"], git_id, "tested commit")
    tree = _match(manifest["tested_tree"], git_id, "tested tree")
    policy = _match(manifest["policy_sha256"], r"[0-9a-f]{64}", "policy digest")
    run = _match(manifest["run_id"], r"[A-Za-z0-9_.:-]{1,128}", "run ID")
    rows = manifest["candidates"]
    if not isinstance(rows, list) or not rows:
        raise ValueError("merge batch requires ordered candidates")
    candidates, seen = [], set()
    for row in rows:
        _fields(row, "number head")
        number = row["number"]
        if type(number) is not int or number <= 0 or number in seen:
            raise ValueError("invalid or duplicate merge batch PR number")
        candidates.append(Candidate(number, _match(row["head"], git_id, "head")))
        seen.add(number)
    return BatchIdentity(repository, target, base, tuple(candidates), policy), commit, tree, run


def verify_manifest(manifest: dict, *, expected: BatchIdentity, required_gates,
                    tested_tree, compose_tree, receipt) -> GateReceipt:
    """Bind the frozen sequence, composed tree and passing CI to one identity.

    The caller supplies expected base/heads and policy from its acceptance
    context. `tested_tree(commit)` resolves the actual commit object,
    `compose_tree(batch)` returns the independently combined tree, and
    `receipt(run_id)` reads trusted evidence for that specific run.
    """
    batch, commit, tree, run = _read_manifest(manifest)
    if batch != expected:
        raise ValueError("merge batch repository, base, ordered heads or policy changed")
    if tested_tree(commit) != tree or compose_tree(batch) != tree:
        raise ValueError("merge batch tested tree differs from the expected composition")
    required = frozenset(required_gates)
    if not required:
        raise ValueError("merge batch requires an externally supplied gate policy")
    actual = receipt(run)
    if (not isinstance(actual, GateReceipt) or actual.batch != batch
            or actual.commit != commit or actual.tree != tree
            or actual.conclusion != "success" or not required.issubset(actual.gates)):
        raise ValueError("merge batch does not have matching passing CI evidence")
    return actual


def split_failed_batch(batch: BatchIdentity) -> tuple[BatchIdentity, ...]:
    """Bisect an ordered failing batch into independent repro candidates.

    Each half needs its own composed tree and evidence, including when both
    pass and the failure only occurs in the original combination.
    """
    from dataclasses import replace

    if len(batch.candidates) <= 1:
        return (batch,) if batch.candidates else ()
    middle = len(batch.candidates) // 2
    return (replace(batch, candidates=batch.candidates[:middle]),
            replace(batch, candidates=batch.candidates[middle:]))
