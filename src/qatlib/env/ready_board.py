"""Read the public cache-ready index. This module never publishes cache data."""
from __future__ import annotations

from datetime import datetime
import hashlib
import json
from pathlib import Path
import platform
import re
import sys
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, build_opener

SCHEMA = "qatlib.cache-ready/v1"
SNAPSHOT_SCHEMA = "qatlib.cache-snapshot/v1"
MAX_BYTES = 1024 * 1024


def _shape(value, fields, field):
    if not isinstance(value, dict) or set(value) != set(fields.split()):
        raise ValueError(f"invalid ready board fields for {field}")


def _matches(value, pattern, field):
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise ValueError(f"invalid ready board {field}")


def _https(url):
    parsed = urlsplit(url) if isinstance(url, str) else None
    if not parsed or parsed.scheme != "https" or not parsed.hostname or parsed.username is not None \
            or parsed.password is not None or parsed.query or parsed.fragment or any(c.isspace() for c in url):
        raise ValueError("ready board URLs must be anonymous HTTPS links")
    return url


def _digest(snapshot: dict) -> str:
    canonical = json.dumps(snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


def validate(board: dict) -> dict:
    """Validate pointers and their embedded, content-addressed snapshot records.

    Each record covers one platform/architecture and one shard. The digest is
    SHA-256 of the snapshot object alone, encoded as ASCII JSON with sorted
    keys and no whitespace. A consumer can pin that digest independently.
    """
    _shape(board, "schema repository ref baselines", "index")
    if board["schema"] != SCHEMA:
        raise ValueError("unsupported cache-ready schema")
    _matches(board["repository"], r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", "repository")
    _matches(board["ref"], r"refs/(?:heads|tags)/[A-Za-z0-9_./-]+", "ref")
    entries = board["baselines"]
    if not isinstance(entries, list):
        raise ValueError("ready board baselines must be an array")
    seen = set()
    for entry in entries:
        _shape(entry, "snapshot_id snapshot_sha256 snapshot", "pointer")
        snapshot = entry["snapshot"]
        _validate_snapshot(snapshot, board["repository"], board["ref"])
        digest = _digest(snapshot)
        if entry["snapshot_sha256"] != digest or entry["snapshot_id"] != "sha256:" + digest:
            raise ValueError("ready board snapshot digest mismatch")
        if digest in seen:
            raise ValueError("duplicate ready board snapshot")
        seen.add(digest)
    return board


def _validate_snapshot(snapshot, repository, ref):
    _shape(snapshot, "schema repository ref status commit tree lean lake platform architecture "
           "lock_sha256 input_sha256 gate_policy_sha256 artifact_manifest_sha256 "
           "targets shard publish_run gate_runs published_at", "snapshot")
    if snapshot["schema"] != SNAPSHOT_SCHEMA or snapshot["repository"] != repository or snapshot["ref"] != ref:
        raise ValueError("ready board snapshot scope or schema mismatch")
    if snapshot["status"] != "ready":
        raise ValueError("ready board snapshot was not declared ready")
    for field in ("commit", "tree"):
        _matches(snapshot[field], r"[0-9a-f]{40}|[0-9a-f]{64}", field)
    if len(snapshot["commit"]) != len(snapshot["tree"]):
        raise ValueError("ready board commit and tree use different object formats")
    for field in ("lock_sha256", "input_sha256", "gate_policy_sha256", "artifact_manifest_sha256"):
        _matches(snapshot[field], r"[0-9a-f]{64}", field)
    for field in ("lean", "lake"):
        _matches(snapshot[field], r"[A-Za-z0-9_+./:@-]{1,128}", field)
    for field in ("platform", "architecture", "shard"):
        _matches(snapshot[field], r"[a-z0-9][a-z0-9_.-]{0,63}", field)
    targets = snapshot["targets"]
    if not isinstance(targets, list) or not targets:
        raise ValueError("ready board requires target coverage")
    for name in targets:
        _matches(name, r"[^\x00-\x20\x7f]{1,256}", "target")
    if len(set(targets)) != len(targets):
        raise ValueError("duplicate ready board target")
    _https(snapshot["publish_run"])
    if not isinstance(snapshot["gate_runs"], list) or not snapshot["gate_runs"]:
        raise ValueError("ready board requires gate run links")
    for url in snapshot["gate_runs"]:
        _https(url)
    _matches(snapshot["published_at"], r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?Z", "UTC timestamp")
    datetime.fromisoformat(snapshot["published_at"])


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate field in ready board JSON")
    return result


def parse(raw: bytes) -> dict:
    if len(raw) > MAX_BYTES:
        raise ValueError("ready board exceeds 1 MiB")
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
    except (UnicodeError, json.JSONDecodeError, RecursionError) as error:
        raise ValueError("invalid ready board JSON") from error
    return validate(data)


class _AnonymousRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return super().redirect_request(req, fp, code, msg, headers, _https(newurl))


def read(*, source: str | None = None, file: Path | None = None) -> dict:
    if (source is None) == (file is None):
        raise ValueError("provide exactly one ready board URL or file")
    if file is not None:
        with Path(file).expanduser().open("rb") as stream:
            return parse(stream.read(MAX_BYTES + 1))
    with build_opener(_AnonymousRedirect()).open(_https(source), timeout=15) as stream:
        return parse(stream.read(MAX_BYTES + 1))


def select_baseline(board: dict, *, os_name: str | None = None, architecture: str | None = None,
                    targets=(), lean: str | None = None, lock_sha256: str | None = None) -> dict | None:
    """Select the most recent compatible published baseline for this host."""
    os_name = (os_name or sys.platform).lower()
    os_name = {"darwin": "macos", "win32": "windows"}.get(os_name, os_name)
    architecture = (architecture or platform.machine()).lower()
    architecture = {"amd64": "x86_64", "arm64": "aarch64"}.get(architecture, architecture)
    required = set(targets)
    candidates = []
    for entry in board["baselines"]:
        snapshot = entry["snapshot"]
        if (snapshot["platform"] == os_name and snapshot["architecture"] == architecture
                and required.issubset(snapshot["targets"])
                and (lean is None or lean == snapshot["lean"])
                and (lock_sha256 is None or lock_sha256 == snapshot["lock_sha256"])):
            candidates.append(entry)
    return max(candidates, key=lambda entry: (
        datetime.fromisoformat(entry["snapshot"]["published_at"]), entry["snapshot_id"]), default=None)


def example_fixture() -> dict:
    """Return synthetic ready data suitable for a static board or offline tests."""
    repository, ref = "example/lean-project", "refs/heads/main"
    snapshot = {
        "schema": SNAPSHOT_SCHEMA, "repository": repository, "ref": ref, "status": "ready",
        "commit": "1" * 40, "tree": "2" * 40, "lean": "leanprover/lean4:v4.35.0", "lake": "5.0.0",
        "platform": "linux", "architecture": "x86_64", "lock_sha256": "3" * 64,
        "input_sha256": "4" * 64, "gate_policy_sha256": "5" * 64, "artifact_manifest_sha256": "6" * 64,
        "targets": ["Example"], "shard": "root",
        "publish_run": "https://example.org/lean-project/runs/20",
        "gate_runs": ["https://example.org/lean-project/runs/19"],
        "published_at": "2026-12-03T00:00:00Z",
    }
    digest = _digest(snapshot)
    return {"schema": SCHEMA, "repository": repository, "ref": ref, "baselines": [
        {"snapshot_id": "sha256:" + digest, "snapshot_sha256": digest, "snapshot": snapshot},
    ]}
