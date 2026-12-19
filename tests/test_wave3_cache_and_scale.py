"""Regression coverage for shared caches and the Wave 3 coordination ports."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Event
import time
from types import SimpleNamespace

import pytest

from qatlib import cli
from qatlib.env import cache, checkpoint, ci, gates, prepare, r2_cache, ready_board, singleflight, telemetry, workspace
from qatlib.forge import batch
from qatlib.lean import doc_references
from qatlib.retrieve import import_cone


_FLIGHT_CHILD = """
from pathlib import Path
import sys
from qatlib.env.singleflight import key_lock, run_once
root, mode = Path(sys.argv[1]), sys.argv[2]
if mode == 'hold':
    with key_lock(root, 'work'):
        print('locked', flush=True)
        sys.stdin.read()
else:
    output = root / 'result'
    def produce():
        with (root / 'runs').open('a') as stream:
            stream.write('production\\n')
        staged = root / 'staged'
        staged.write_text('ready')
        staged.replace(output)
        return 'ready'
    print(run_once(root, 'work',
                   reusable=lambda: output.read_text() if output.exists() else None,
                   produce=produce))
"""


def test_singleflight_reuses_published_result_and_recovers_after_owner_dies(tmp_path):
    command = [sys.executable, "-c", _FLIGHT_CHILD, str(tmp_path)]
    with subprocess.Popen([*command, "hold"], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, text=True) as holder:
        try:
            with ThreadPoolExecutor() as executor:
                try:
                    assert executor.submit(holder.stdout.readline).result(timeout=20).strip() == "locked"
                except BaseException:
                    holder.kill()
                    raise
            with pytest.raises(subprocess.TimeoutExpired):
                with singleflight.key_lock(tmp_path, "work", deadline=time.monotonic() + 0.05):
                    pytest.fail("an expired waiter must not steal a live owner's lock")
            with subprocess.Popen([*command, "work"], stdout=subprocess.PIPE, text=True) as first, \
                    subprocess.Popen([*command, "work"], stdout=subprocess.PIPE, text=True) as second:
                try:
                    holder.kill()
                    holder.wait(timeout=20)
                    assert first.communicate(timeout=20)[0].strip() == "ready"
                    assert second.communicate(timeout=20)[0].strip() == "ready"
                    assert first.returncode == second.returncode == 0
                finally:
                    for child in (first, second):
                        if child.poll() is None:
                            child.kill()
        finally:
            if holder.poll() is None:
                holder.kill()
                holder.wait(timeout=20)
    assert (tmp_path / "runs").read_text().splitlines() == ["production"]


def test_shared_cache_lock_coordinates_with_legacy_gc(tmp_path):
    with cache.cache_activity(tmp_path), cache.cache_activity(tmp_path):
        with pytest.raises(BlockingIOError):
            with workspace.locked_file(tmp_path / ".fetch.lock", blocking=False):
                pytest.fail("legacy maintenance must exclude modern activity")
    with workspace.cache_lock(tmp_path):
        with pytest.raises(subprocess.TimeoutExpired):
            with cache.cache_activity(tmp_path, deadline=time.monotonic() + 0.05):
                pytest.fail("new fetch must honor old exclusive holders")


@pytest.mark.parametrize("status, payload", [("200", b"manifest"), ("404", None)])
def test_manifest_singleflight_only_reuses_overlapping_results(tmp_path, monkeypatch, status, payload):
    root = tmp_path / "cache"
    root.mkdir()
    spool = root / ".qatlib-manifests"
    entered, waiting = Event(), Event()
    original_lock = cache.key_lock
    original_replace = Path.replace
    wall_stamp = time.time_ns()
    coarse_stamp = wall_stamp - 4_000_000
    calls, owners = [], []

    @contextmanager
    def observe_lock(*args, **kwargs):
        owners.append(None)
        if len(owners) == 2:
            waiting.set()
        with original_lock(*args, **kwargs):
            yield

    def replace_with_coarse_mtime(staged, target):
        if target.parent == spool:
            os.utime(staged, ns=(coarse_stamp, coarse_stamp))
        return original_replace(staged, target)

    def fetch(url, destination):
        calls.append(url)
        if len(calls) == 1:
            entered.set()
            assert waiting.wait(10)
        if payload is not None:
            destination.write_bytes(payload)
        return status

    monkeypatch.setattr(cache, "key_lock", observe_lock)
    # Windows Python 3.12 can return the same tick from both coarse clocks.
    monkeypatch.setattr(cache, "time", SimpleNamespace(
        time_ns=lambda: wall_stamp,
        monotonic_ns=lambda: 1_000_000,
        perf_counter_ns=time.perf_counter_ns,
    ))
    monkeypatch.setattr(Path, "replace", replace_with_coarse_mtime)
    url = "https://cache.example.test/project/revision.jsonl"

    def fetch_for(name):
        target = tmp_path / name
        assert cache.fetch_manifest(root, url, "fixture-auth", target, fetch) == status
        return target.read_bytes() if target.exists() else None

    with ThreadPoolExecutor() as executor:
        first = executor.submit(fetch_for, "first")
        assert entered.wait(10)
        second = executor.submit(fetch_for, "second")
        assert first.result(timeout=15) == second.result(timeout=15) == payload
    assert calls == [url]
    entry, = spool.glob("*.jsonl")
    future_stamp = time.time_ns() + 10_000_000_000
    os.utime(entry, ns=(future_stamp, future_stamp))
    assert fetch_for("later") == payload
    assert calls == [url, url]
    assert "fixture-auth" not in entry.read_text()


def test_object_downloads_deduplicate_and_different_keys_make_progress(tmp_path, monkeypatch):
    root = tmp_path / "cache"
    env = {"LAKE_CACHE_DIR": str(root)}
    blobs = {r2_cache._lake_byte_hash(data): data for data in (b"first", b"other")}
    a, b = blobs
    assert singleflight.key_slot("artifact:" + a, slots=16384) != singleflight.key_slot("artifact:" + b, slots=16384)
    first_entered, other_finished = Event(), Event()
    downloaded = []

    def fetch(downloads, endpoint, scope, project, env, package, staging):
        downloaded.extend(downloads)
        if a in downloads:
            first_entered.set()
            assert other_finished.wait(10)
        for key, path in downloads.items():
            path.write_bytes(blobs[key])

    monkeypatch.setattr(prepare, "_fetch_artifacts", fetch)
    for key in blobs:
        (tmp_path / key).write_text(f'"2026-03-17"\n["0000000000000001","{key}.ltar"]\n')

    def restore(key):
        with cache.cache_activity(root):
            prepare._restore_artifacts(tmp_path, tmp_path / key,
                                       {"artifactEndpoint": "https://cache.example.test"}, "test", env, "Example")

    with ThreadPoolExecutor() as executor:
        first = executor.submit(restore, a)
        assert first_entered.wait(10)
        waiter = executor.submit(restore, a)
        try:
            executor.submit(restore, b).result(timeout=10)
        finally:
            other_finished.set()
        first.result(timeout=15)
        waiter.result(timeout=15)
    assert downloaded == [a, b]
    assert {path.name: path.read_bytes() for path in (root / "artifacts").iterdir()} == {
        f"{key}.ltar": content for key, content in blobs.items()
    }


def test_ltar_fallback_visits_mapping_namespace_once(tmp_path, monkeypatch):
    root, build = tmp_path / "cache", tmp_path / "build"
    namespace = root / "outputs/Example"
    namespace.mkdir(parents=True)
    (root / "artifacts").mkdir()
    lean = build / "lib/lean"
    lean.mkdir(parents=True)
    for number in range(10):
        name = f"{number:016x}"
        (root / "artifacts" / (name + ".ltar")).write_bytes(name.encode())
        (namespace / (name + ".json")).write_text(json.dumps({"data": name + ".ltar"}))
        (lean / f"Module{number}.trace").write_text(json.dumps({"depHash": name}))
    real_glob, queries = Path.glob, []

    def glob(path, pattern, *args, **kwargs):
        if path == namespace:
            queries.append(pattern)
        return real_glob(path, pattern, *args, **kwargs)

    monkeypatch.setattr(Path, "glob", glob)
    ci.restore_ltars(tmp_path / "missing", root, build)
    assert queries == ["*.json"]
    assert len(list((build / "ir").glob("*.ltar"))) == 10


def _zip(pool, key, content, timestamp):
    path = pool / (key + ".zip")
    path.write_bytes(content)
    os.utime(path, (timestamp, timestamp))
    return path


def test_workspace_gc_bounds_checkpoints_by_age_and_bytes(tmp_path, monkeypatch):
    root = tmp_path / "cache"
    pool = root / "checkpoints"
    pool.mkdir(parents=True)
    now = time.time()
    expired = _zip(pool, "a" * 64, b"old", now - 120)
    over_limit = _zip(pool, "b" * 64, b"middle", now - 30)
    retained = _zip(pool, "c" * 64, b"new", now - 10)
    orphan = _zip(pool, "checkpoint-abc123xy", b"partial", now - 150)
    unknown = _zip(pool, "do-not-own", b"keep", now - 200)
    moved = tmp_path / "trash"
    moved.mkdir()
    monkeypatch.setattr(workspace, "remove_derived", lambda path, env=None: path.rename(moved / path.name))
    monkeypatch.setenv("QATLIB_CHECKPOINT_MAX_AGE", "60")
    monkeypatch.setenv("QATLIB_CHECKPOINT_MAX_BYTES", "4")
    preview = workspace.gc(root, workspace=tmp_path, scope="*", age=60)
    assert preview["checkpoints"] == 3
    assert preview["checkpoint_bytes"] == len(b"oldmiddlepartial")
    assert all(path.exists() for path in (expired, over_limit, orphan, retained, unknown))
    applied = workspace.gc(root, workspace=tmp_path, scope="*", age=60, apply=True)
    assert applied["checkpoint_trash_bytes"] >= applied["checkpoint_bytes"]
    assert applied["physical_bytes_freed_estimate"] == 0
    assert {path.name for path in moved.iterdir()} == {expired.name, over_limit.name, orphan.name}
    assert retained.exists() and unknown.exists()


@pytest.mark.parametrize("operation", ["restore", "capture"])
def test_checkpoint_gc_cannot_evict_while_archive_is_in_use(tmp_path, monkeypatch, operation):
    cache_root = tmp_path / "cache"
    env = {"LAKE_CACHE_DIR": str(cache_root)}
    pool = cache_root / "checkpoints"
    pool.mkdir(parents=True)
    key = "a" * 64
    archive = _zip(pool, key, b"existing", 1)
    monkeypatch.setattr(checkpoint, "local_identity", lambda project: key)
    entered, release = Event(), Event()

    def access(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        assert archive.read_bytes() == b"existing"
        return {"modules": 1}

    monkeypatch.setattr(checkpoint, "_" + operation, access)
    monkeypatch.setattr(workspace, "remove_derived", lambda path, env=None: path.rename(tmp_path / "trashed.zip"))
    with ThreadPoolExecutor() as executor:
        active = executor.submit(getattr(checkpoint, operation), tmp_path, env)
        try:
            assert entered.wait(10)
            with pytest.raises(BlockingIOError):
                checkpoint.collect(pool, env, apply=True, blocking=False)
        finally:
            release.set()
        assert active.result(timeout=15)["modules"] == 1


def test_compile_waiter_restores_completed_producers_checkpoint(tmp_path, monkeypatch):
    first, second, cache_root = (tmp_path / name for name in ("first", "second", "cache"))
    for project in (first, second):
        project.mkdir()
        (project / "lean-toolchain").write_text("same")
    env = {"LAKE_CACHE_DIR": str(cache_root)}
    monkeypatch.setattr(checkpoint, "local_identity", lambda project: "same-sources-and-lock")
    entered, waiting = Event(), Event()
    restored, published = [], []
    original_lock = cache.key_lock

    def wait_for_producer(*args, **kwargs):
        waiting.set()
        return original_lock(*args, **kwargs)

    def restore(project, env):
        assert published == ["compiled"]
        restored.append(project)

    def produce():
        entered.set()
        assert waiting.wait(10)
        published.append("compiled")

    def reuse():
        assert restored == [second]
        return "reused"

    monkeypatch.setattr(cache, "key_lock", wait_for_producer)
    monkeypatch.setattr(checkpoint, "restore", restore)
    with ThreadPoolExecutor() as executor:
        producer = executor.submit(cache.compile_once, first, env, ["Example"], produce)
        assert entered.wait(10)
        waiter = executor.submit(cache.compile_once, second, env, ["Example"], reuse)
        producer.result(timeout=15)
        assert waiter.result(timeout=15) == "reused"


def test_doc_index_keeps_latest_32_source_layers_and_file_records(tmp_path, monkeypatch):
    from qatlib.env import trash

    monkeypatch.delenv("QATLIB_DOC_REFERENCE_SOURCE_LIMIT", raising=False)
    moved = tmp_path / "trash"
    moved.mkdir()
    monkeypatch.setattr(trash, "trash", lambda path: path.rename(moved / path.name))
    sources = {"Example.lean": "def answer := 42\n"}
    identity = doc_references.input_identity(sources, toolchain="lean", manifest="{}", tree="current")
    for index in range(35):
        path = tmp_path / f"source-{index:064x}.json"
        path.write_text("{}")
        os.utime(path, (index + 1, index + 1))
    dep = tmp_path / ("dependency-" + "1" * 64 + ".json")
    dep.write_text("dependency")
    layer = doc_references.cached_layer(sources, identity, tmp_path)
    assert len(list(tmp_path.glob("source-*.json"))) == 32
    assert len(list(moved.iterdir())) == 4
    assert dep.read_text() == "dependency"
    assert len(list((tmp_path / "files").glob("*.json"))) == 1
    stats = {}
    assert doc_references.cached_layer(sources, identity, tmp_path, statistics=stats,
                                       source_cache_limit=2) == layer
    assert stats["layer_hits"] == 1
    assert len(list(tmp_path.glob("source-*.json"))) == 2


def test_doc_index_atomic_write_preserves_previous_layer(tmp_path, monkeypatch):
    target = tmp_path / "entry.json"
    old = doc_references.LayerIndex({"parser": "old"}, {})
    doc_references.write_cache(target, old)
    real_replace = Path.replace

    def refuse(path, destination):
        if destination == target:
            assert target.read_bytes() != path.read_bytes()
            raise OSError("simulated publication failure")
        return real_replace(path, destination)

    monkeypatch.setattr(Path, "replace", refuse)
    with pytest.raises(OSError, match="publication failure"):
        doc_references.write_cache(target, doc_references.LayerIndex({"parser": "new"}, {}))
    assert doc_references.read_cache(target, old.identity) == old


def test_ready_fixture_selector_and_cli(tmp_path, monkeypatch, capsys):
    fixture = Path(__file__).parent / "fixtures/cache-ready/ready.json"
    board = ready_board.read(file=fixture)
    assert board == ready_board.example_fixture()
    expected = board["baselines"][0]
    assert ready_board.select_baseline(board, os_name="linux", architecture="AMD64", targets=["Example"]) == expected
    assert ready_board.select_baseline(board, os_name="linux", architecture="x86_64", targets=["other"]) is None
    assert ready_board.select_baseline(board, os_name="linux", architecture="aarch64") is None
    monkeypatch.setattr(ready_board.sys, "platform", "linux")
    monkeypatch.setattr(ready_board.platform, "machine", lambda: "x86_64")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("QATLIB_CACHE_READY_URL", "https://unused.example.test/ready.json")
    assert cli.main(["cache", "ready", "--file", str(fixture), "--json"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["data"]["recommended"] == expected
    assert not list(tmp_path.iterdir())


def test_ready_fetches_without_credentials_and_rejects_tampered_data(monkeypatch):
    board = ready_board.example_fixture()
    calls = []

    class Opener:
        def open(self, url, *, timeout):
            calls.append((url, timeout))
            return io.BytesIO(json.dumps(board).encode())

    monkeypatch.setattr(ready_board, "build_opener", lambda handler: Opener())
    url = "https://index.example.test/ready.json"
    assert ready_board.read(source=url) == board and calls == [(url, 15)]
    with pytest.raises(ValueError, match="anonymous HTTPS"):
        ready_board.read(source="https://fixture@index.example.test/ready.json")
    with pytest.raises(ValueError, match="duplicate field"):
        ready_board.parse(b'{"schema": "v0", "schema": "v1"}')
    for key, value in (("commit", "f" * 40), ("status", "partial"), ("published_at", "bad")):
        invalid = deepcopy(board)
        invalid["baselines"][0]["snapshot"][key] = value
        with pytest.raises(ValueError):
            ready_board.validate(invalid)


def test_context_ports_inject_without_mutating_legacy_ci(tmp_path):
    from qatlib_env import ci as legacy

    credential = "LAKE_EXAMPLE_CACHE_KEY"
    env = {"SECRET": "hidden"}

    def run(context):
        assert context.env["SECRET"] not in repr(context)
        assert ci.profile("Example", context.env, context.project) == ("Example", ["Example.Test"], "owner/example")
        assert r2_cache.credential_variables("Example", context.env) == (credential,)
        return prepare.identity(context.project, context.env)

    spec = gates.GateSpec(
        build=run, profile=lambda default, package, env, project: (package, [package + ".Test"], "owner/example"),
        prepare_identity=lambda default, project, env: "fixture-identity",
        credential_variables={"Example": credential},
    )
    context = gates.RunContext(tmp_path, env, spec)
    assert gates.run_gate("build", context) == "fixture-identity"
    assert legacy is ci
    assert ci.profile("Example", {}) == ("Example", ["Example"], "")
    assert env == {"SECRET": "hidden"}


def test_telemetry_is_opt_in_nested_and_content_free(tmp_path, monkeypatch):
    record = tmp_path / "metrics.jsonl"
    monkeypatch.delenv(telemetry.ENV_VAR, raising=False)
    with telemetry.span(telemetry.Phase.PREPARE):
        pass
    assert not record.exists()
    env = {telemetry.ENV_VAR: str(record)}
    with telemetry.span(telemetry.Phase.BUILD_GATE, env=env):
        with pytest.raises(ValueError, match="token-content"):
            with prepare.phase("prepare", telemetry_env=env, private="source-content"):
                raise ValueError("token-content")
        with pytest.raises(KeyboardInterrupt):
            with telemetry.span(telemetry.Phase.CHECK, env=env, attempt=2):
                raise KeyboardInterrupt()
    raw = record.read_text()
    assert "token-content" not in raw and "source-content" not in raw and str(tmp_path) not in raw
    failed, cancelled, outer = map(json.loads, raw.splitlines())
    assert failed["status"] == "error" and cancelled["status"] == "cancelled" and outer["status"] == "ok"
    assert failed["parent_span"] == cancelled["parent_span"] == outer["span_id"]
    assert cancelled["attempt"] == 2 and outer["parent_span"] is None
    assert all(row["schema_version"] == 1 and row["elapsed_ms"] >= 0 for row in (failed, cancelled, outer))


def test_batch_requires_exact_order_tree_and_passing_receipt():
    heads = tuple(batch.Candidate(i, str(i) * 40) for i in (1, 2, 3))
    expected = batch.BatchIdentity("example/repo", "refs/heads/main", "a" * 40, heads, "b" * 64)
    evidence = batch.GateReceipt(expected, "c" * 40, "d" * 40, frozenset({"build", "audit"}), "success")
    manifest = {
        "schema": batch.SCHEMA, "repository": expected.repository, "target_ref": expected.target_ref,
        "base": expected.base, "candidates": [vars(candidate) for candidate in heads],
        "policy_sha256": expected.policy_sha256, "tested_commit": evidence.commit,
        "tested_tree": evidence.tree, "run_id": "123",
    }

    def verify(data, actual=evidence, composed=evidence.tree):
        return batch.verify_manifest(data, expected=expected, required_gates=["build", "audit"],
                                     tested_tree=lambda commit: evidence.tree, compose_tree=lambda identity: composed,
                                     receipt=lambda run_id: actual)

    assert verify(manifest) is evidence
    with pytest.raises(ValueError, match="ordered heads"):
        verify({**manifest, "candidates": manifest["candidates"][::-1]})
    with pytest.raises(ValueError, match="expected composition"):
        verify(manifest, composed="e" * 40)
    with pytest.raises(ValueError, match="passing CI"):
        verify(manifest, replace(evidence, gates=frozenset({"build"})))
    left, right = batch.split_failed_batch(expected)
    assert left.candidates + right.candidates == heads and len(left.candidates) == 1
    assert batch.split_failed_batch(left) == (left,)


def test_import_cone_only_uses_public_edges_for_declaration_coverage():
    sources = {
        "Leaf": "module\npublic def leaf := 1\ndef hidden := 0\n",
        "Pub": "\ufeff/- comment -/\nmodule\npublic\nimport Leaf\npublic def pub := leaf\n",
        "Priv": "module\nimport Leaf\npublic def priv := leaf\n",
    }
    public = import_cone.suggest_imports(sources, ["leaf", "pub"], module_consumer=True)
    assert public.imports == ("Pub",) and public.closure == ("Leaf", "Pub")
    assert public.status == "unverified" and "re-export" in public.warnings
    private = import_cone.suggest_imports(sources, ["leaf", "priv", "hidden"], module_consumer=True)
    assert set(private.imports) == {"Leaf", "Priv"} and private.missing_declarations == ("hidden",)


def test_import_cone_reports_dynamic_and_missing_coverage():
    sources = {
        "Instances": "module\nimport Missing\npublic def anchor := 1\ninstance : Inhabited Nat := ⟨0⟩\n",
        "Macros": 'module\nmacro "foo" : term => `(0)\n',
        "Export": "module\nexport Instances (generated)\n",
    }
    cone = import_cone.suggest_imports(sources, ["anchor", "generated"])
    assert cone.imports == ("Instances",)
    assert cone.missing_modules == ("Missing",) and cone.missing_declarations == ("generated",)
    assert {"instance-resolution", "macro-or-notation", "re-export"} <= set(cone.warnings)


def test_import_cone_suggestion_agrees_with_lean_435_consumer(tmp_path):
    from tests._toolchain_fixture import real_tools
    tools, env = real_tools(tmp_path, {**os.environ, "LEAN_PATH": str(tmp_path)})
    sources = {
        "Leaf": "module\npublic def leaf := 1\n",
        "Pub": "module\npublic import Leaf\npublic def pub := 2\n",
        "Priv": "module\nimport Leaf\npublic def priv := 3\n",
    }
    command = [str(tools.lean)]
    for name, source in sources.items():
        (tmp_path / f"{name}.lean").write_text(source)
        subprocess.run([*command, "-o", name + ".olean", name + ".lean"],
                       cwd=tmp_path, env=env, check=True, capture_output=True, timeout=30)
    result = import_cone.suggest_imports(sources, ["leaf", "pub"], module_consumer=True)
    consumer = tmp_path / "Consumer.lean"
    content = "module\n" + "".join(f"import {name}\n" for name in result.imports)
    consumer.write_text(content + "#check leaf\n#check pub\n")
    subprocess.run([*command, consumer.name], cwd=tmp_path, env=env, check=True, capture_output=True, timeout=30)
    consumer.write_text("module\nimport Priv\n#check leaf\n")
    invalid = subprocess.run([*command, consumer.name], cwd=tmp_path, env=env,
                             capture_output=True, timeout=30)
    assert invalid.returncode != 0 and b"leaf" in invalid.stdout + invalid.stderr
