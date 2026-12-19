from concurrent.futures import ThreadPoolExecutor
import errno
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

import pytest

from qatlib.env import locked_package_pool as pool, prepare, toolchain
from qatlib.env.singleflight import key_lock, key_slot


def synthetic_build(root):
    build = root / ".lake/build"
    for name, data in {
        "lib/lean/Dep.olean": b"olean for Dep",
        "lib/lean/Dep.ilean": b"ilean for Dep",
        "ir/Dep.c": b"generated C",
        "ir/Dep.setup.json": b"private producer path",
        "lib/lean/Dep.trace": json.dumps({"schemaVersion": "2025-09-10",
                                        "depHash": "a" * 16, "inputs": [["/private/source", "b" * 16]]}).encode(),
    }.items():
        file = build / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(data)
    return build


def recycle_fixture(path):
    dest = path.with_name(path.name + ".recycled")
    path.rename(dest)
    return {"original_path": str(path), "recycled": True}


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    settings = pool.Settings(root / "pool", "domain-a", False, False, True)
    store = pool.SeedPool(settings)
    producer = root / "producer"
    target = root / "consumer"
    target.mkdir()
    synthetic_build(producer)
    identity = {"schema_version": pool.SCHEMA, "trust_domain": "domain-a", "revision": "a" * 40,
                "toolchain": "Lean 4.35.0", "platform": "platform-a"}
    # Deterministic private-copy path regardless of the runner filesystem.
    monkeypatch.setattr(pool, "_clone", unsupported_clone)
    monkeypatch.setattr(pool, "_local_volume", lambda path: True)
    monkeypatch.setattr(pool.trash, "trash", recycle_fixture)
    return store, pool.Seed(producer, identity), pool.Seed(target, identity)


def unsupported_clone(*args):
    raise OSError(errno.ENOTSUP, "test volume does not clone")


def verified(*args):
    pass


def publish(store, seed):
    result = store.publish(seed, verify=verified)
    assert result["status"] == "published", result
    return store.entries / seed.key


def test_private_copy_is_independent_and_excludes_path_metadata(fixture):
    store, producer, consumer = fixture
    entry = publish(store, producer)
    result = store.materialize(consumer)
    assert result["status"] == "pool_seed_hit" and result["materialization_mode"] == "copy", result
    source = entry / "build/lib/lean/Dep.olean"
    target = consumer.package / ".lake/build/lib/lean/Dep.olean"
    assert not os.path.samestat(source.stat(), target.stat())
    target.write_bytes(b"user write")
    assert source.read_bytes() == b"olean for Dep"
    assert (producer.package / ".lake/build/lib/lean/Dep.olean").read_bytes() == b"olean for Dep"
    trace = json.loads((target.parent / "Dep.trace").read_bytes())
    assert trace == {"schemaVersion": "2025-09-10", "depHash": "a" * 16}
    assert not (target.parent.parent.parent / "ir/Dep.setup.json").exists()
    assert store.materialize(consumer)["reason"] == "existing_build"


@pytest.mark.parametrize("field", ["toolchain", "platform", "trust_domain", "revision"])
def test_seed_identity_rejects_wrong_key_even_with_directory_at_expected_location(fixture, field):
    store, producer, consumer = fixture
    source = publish(store, producer)
    bad = pool.Seed(consumer.package, {**consumer.identity, field: "different"})
    source.rename(store.entries / bad.key)
    root = store._root()
    store._update_ledger(root, bad.key, "copy", None)
    result = store.materialize(bad)
    assert result["reason"] == "validation" and not (consumer.package / ".lake/build").exists()


@pytest.mark.parametrize("damage", ["digest", "path", "symlink", "hardlink"])
def test_corrupt_or_redirected_seed_is_rejected(fixture, damage, tmp_path):
    store, producer, consumer = fixture
    entry = publish(store, producer)
    target = entry / "build/lib/lean/Dep.olean"
    if damage == "path":
        manifest = entry / "manifest.json"
        record = json.loads(manifest.read_bytes())
        record["files"][0][0] = "../outside.c"
        manifest.chmod(0o600)
        manifest.write_text(json.dumps(record), encoding="utf-8")
        manifest.chmod(0o444)
    elif damage == "digest":
        target.chmod(0o600)
        target.write_bytes(b"x" * target.stat().st_size)
        target.chmod(0o444)
    else:
        target.parent.chmod(0o755)
        moved = tmp_path / "outside.olean"
        target.rename(moved)
        try:
            if damage == "hardlink":
                os.link(moved, target)
            else:
                target.symlink_to(moved)
        except OSError:
            pytest.skip("test process cannot create the requested link")
        target.parent.chmod(0o555)
    result = store.materialize(consumer)
    assert result["reason"] == "validation", result
    assert not (consumer.package / ".lake/build").exists()


@pytest.mark.parametrize("code,reason", [(errno.ENOSPC, "capacity"), (errno.EACCES, "permission")])
def test_failed_clone_does_not_copy_even_when_copy_is_enabled(fixture, monkeypatch, code, reason):
    if os.name == "nt":
        pytest.skip("Windows only uses private copy")
    store, producer, consumer = fixture
    publish(store, producer)

    def fail(source, target):
        target.write_bytes(b"partial staging")
        raise OSError(code, "clone operation failed")

    monkeypatch.setattr(pool, "_clone", fail)
    monkeypatch.setattr(pool, "_copy", lambda *a: pytest.fail("unexpected copy after clone I/O error"))
    result = store.materialize(consumer)
    assert result["reason"] == reason and result["trash"]["recycled"]
    assert not (consumer.package / ".lake/build").exists()


def test_clone_unavailable_without_explicit_copy(fixture):
    store, producer, consumer = fixture
    publish(store, producer)
    consumer_store = pool.SeedPool(pool.Settings(store.root, "domain-a", False, False, False))
    result = consumer_store.materialize(consumer)
    assert result["materialization_mode"] == "none" and result["reason"] == "reflink_unavailable"


def test_clone_probe_detects_a_shared_inode(fixture, monkeypatch):
    if os.name == "nt":
        pytest.skip("Windows only uses private copy")
    store, producer, consumer = fixture
    publish(store, producer)
    monkeypatch.setattr(pool, "_clone", os.link)
    result = store.materialize(consumer)
    assert result["reason"] == "validation"
    assert not (consumer.package / ".lake/build").exists()


def test_rejected_lake_validation_hides_build_even_when_trash_unavailable(fixture, monkeypatch):
    store, producer, consumer = fixture
    publish(store, producer)
    monkeypatch.setattr(pool, "_clone", lambda src, dst: pool._copy(src, dst, None))

    def cannot_recycle(path):
        raise pool.trash.TrashError("fixture: Trash unavailable")

    def invalid_trace(*args):
        raise pool.Rejected("fixture: native verification failed")

    monkeypatch.setattr(pool.trash, "trash", cannot_recycle)
    result = store.materialize(consumer, verify=invalid_trace)
    assert result["reason"] == "validation" and result["trash"]["moved_to_trash"] is False
    assert not (consumer.package / ".lake/build").exists()
    assert Path(result["trash"]["original_path"]).name.startswith(".qatlib-rejected-")


def test_singleflight_same_key_and_different_keys(fixture):
    store, producer, _ = fixture
    barrier = threading.Barrier(2, timeout=10)
    calls = []
    different = pool.Seed(producer.package, {**producer.identity, "revision": "b" * 40})
    assert key_slot(producer.key, slots=16384) != key_slot(different.key, slots=16384)

    def verify(entry, modules):
        calls.append(entry.key)
        barrier.wait()

    with ThreadPoolExecutor(max_workers=12) as executor:
        futures = [executor.submit(store.publish, seed, verify=verify)
                   for seed in [producer] * 6 + [different] * 6]
        results = [future.result(timeout=20) for future in futures]
    assert {row["status"] for row in results} == {"published", "published-existing"}
    assert sorted(calls) == sorted([producer.key, different.key])


def test_process_exit_releases_key_lock(tmp_path):
    root = tmp_path.resolve()
    code = ("import os, sys; from pathlib import Path; from qatlib.env.singleflight import key_lock; "
            "lock = key_lock(Path(sys.argv[1]), 'abandoned'); lock.__enter__(); os._exit(61)")
    assert subprocess.run([sys.executable, "-c", code, str(root)], timeout=10).returncode == 61
    with key_lock(root, "abandoned", deadline=time.monotonic() + 2):
        pass


def test_gc_excludes_reader_then_records_a_real_trash_receipt(fixture, monkeypatch):
    store, producer, consumer = fixture
    entry = publish(store, producer)
    transferring = threading.Event()
    release = threading.Event()
    copy = pool._copy

    def held(*args):
        transferring.set()
        assert release.wait(10)
        return copy(*args)

    monkeypatch.setattr(pool, "_copy", held)
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(store.materialize, consumer)
        try:
            assert transferring.wait(10)
            with pytest.raises(subprocess.TimeoutExpired):
                store.gc(age=0, deadline=time.monotonic() + 0.1)
            assert entry.exists()
        finally:
            release.set()
        assert future.result(10)["status"] == "pool_seed_hit"
    receipts = store.gc(age=0, limit=1)
    assert len(receipts) == 1 and receipts[0]["recycled"] and not entry.exists()
    assert (consumer.package / ".lake/build/lib/lean/Dep.olean").read_bytes() == b"olean for Dep"


@pytest.mark.skipif(os.name == "nt", reason="POSIX read-only permissions")
def test_read_only_export_consumer_never_opens_a_lock(fixture, monkeypatch):
    store, producer, consumer = fixture
    store.root.parent.chmod(0o700)
    store = pool.SeedPool(pool.Settings(store.root, "domain-a", False, True, True))
    entry = publish(store, producer)
    store.root.chmod(0o555)
    assert entry.stat().st_mode & 0o777 == 0o555
    assert (entry / "manifest.json").stat().st_mode & 0o777 == 0o444
    reader = pool.SeedPool(pool.Settings(store.root, "domain-a", True, False, True))
    monkeypatch.setattr(pool, "shared_lock", lambda *a, **kw: pytest.fail("consumer acquired a lock"))
    monkeypatch.setattr(pool, "locked_until", lambda *a, **kw: pytest.fail("consumer acquired a lock"))
    before = set(store.root.iterdir())
    assert reader.materialize(consumer)["status"] == "pool_seed_hit"
    assert set(store.root.iterdir()) == before
    with pytest.raises(pool.Rejected, match="retained"):
        store.gc(age=0)


@pytest.mark.skipif(os.name == "nt", reason="POSIX publisher directory permissions")
def test_read_only_export_rejects_group_writable_ancestor(tmp_path):
    ancestor = tmp_path.resolve() / "publisher"
    directory = ancestor / "seeds"
    directory.mkdir(mode=0o700, parents=True)
    ancestor.chmod(0o775)
    reader = pool.SeedPool(pool.Settings(directory, "domain-a", True, False, True))

    with pytest.raises(pool.Rejected, match="publisher directory is replaceable by another identity"):
        reader._root(check_volume=False)


def test_pool_location_rejects_relative_and_redirected_components(tmp_path):
    root = tmp_path.resolve()
    with pytest.raises(ValueError):
        pool.Settings.from_env({"QATLIB_LOCKED_PACKAGE_POOL": "relative/pool"})
    alias = root / "alias"
    try:
        alias.symlink_to(root, target_is_directory=True)
    except OSError:
        pytest.skip("test process cannot create symlinks")
    with pytest.raises(ValueError):
        pool.Settings.from_env({"QATLIB_LOCKED_PACKAGE_POOL": str(alias / "pool")})


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True, stderr=subprocess.PIPE).strip()


def locked_fixture(root):
    remote = root / "remote"
    remote.mkdir()
    git(remote, "init", "-q")
    (remote / "lakefile.toml").write_text('name="dep"\n[[lean_lib]]\nname="Dep"\n', encoding="utf-8")
    (remote / "Dep.lean").write_text("module\npublic def dep : Nat := 42\n", encoding="utf-8")
    (remote / ".gitignore").write_text(".lake/\n", encoding="utf-8")
    git(remote, "add", ".")
    git(remote, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "dep")
    revision = git(remote, "rev-parse", "HEAD")
    projects = []
    url = "https://example.invalid/lean/dep"
    for project in [root / "producer", root / "consumer"]:
        checkout = project / ".lake/packages/dep"
        checkout.parent.mkdir(parents=True)
        git(project, "clone", "--no-hardlinks", str(remote), str(checkout))
        git(checkout, "remote", "set-url", "origin", url)
        (project / "lean-toolchain").write_text("leanprover/lean4:v4.35.0\n", encoding="utf-8")
        (project / "lakefile.toml").write_text(
            f'name="app"\n[[require]]\nname="dep"\ngit="{url}"\nrev="{revision}"\n'
            '[[lean_lib]]\nname="App"\n', encoding="utf-8")
        (project / "App.lean").write_text("import Dep\nexample : dep = 42 := rfl\n", encoding="utf-8")
        (project / "lake-manifest.json").write_text(json.dumps({
            "version": "1.2.0", "name": "app", "packagesDir": ".lake/packages", "lakeDir": ".lake",
            "fixedToolchain": False, "packages": [{"name": "dep", "type": "git", "rev": revision,
                "url": url, "subDir": None, "scope": "", "configFile": "lakefile.toml",
                "manifestFile": "lake-manifest.json", "inherited": False, "inputRev": revision}]}), encoding="utf-8")
        projects.append(project)
    return projects


@pytest.mark.parametrize("reason", ["dirty", "path", "native plugin", "symlink", "submodule"])
def test_ineligible_checkout_never_reaches_seed_store(tmp_path, reason):
    root = tmp_path.resolve()
    producer, _ = locked_fixture(root)
    checkout = producer / ".lake/packages/dep"
    lock = producer / "lake-manifest.json"
    data = json.loads(lock.read_bytes())
    if reason == "dirty":
        (checkout / "Dep.lean").write_text("changed\n", encoding="utf-8")
    elif reason == "path":
        data["packages"][0].update(type="path", dir=".lake/packages/dep")
    else:
        if reason == "native plugin":
            (checkout / "lakefile.toml").write_text(
                'name="dep"\nplugins=["@dep/plugin"]\n[[lean_lib]]\nname="Dep"\n', encoding="utf-8")
            git(checkout, "add", "lakefile.toml")
        elif reason == "symlink":
            try:
                (checkout / "alias").symlink_to(checkout / "Dep.lean")
            except OSError:
                pytest.skip("test process cannot create symlinks")
            git(checkout, "add", "alias")
        else:
            baseline = git(checkout, "rev-parse", "HEAD")
            git(checkout, "update-index", "--add", "--cacheinfo", f"160000,{baseline},nested")
            (checkout / "nested").mkdir()
        git(checkout, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "commit", "-qm", reason)
        data["packages"][0]["rev"] = git(checkout, "rev-parse", "HEAD")
    lock.write_text(json.dumps(data), encoding="utf-8")
    store = pool.WorktreePool(pool.Settings(root / "pool", "domain", False, False, False),
                              producer, os.environ, [], None)
    with pytest.raises(ValueError):
        store.seed("dep")
    assert not store.store.root.exists()


def test_prepare_round_trip_with_native_lake(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    producer, consumer = locked_fixture(root)
    env = {**os.environ, "QATLIB_LOCKED_PACKAGE_POOL": str(root / "pool"),
           "QATLIB_LOCKED_PACKAGE_POOL_ALLOW_COPY": "1", "LAKE_CACHE_DIR": "", "LAKE_ARTIFACT_CACHE": "false"}
    try:
        installed = toolchain.resolve_installed_toolchain(producer, env)
    except toolchain.ToolchainMissing:
        pytest.skip("requires installed Lean 4.35.0")
    env = installed.environment(env)
    git(consumer / ".lake/packages/dep", "status", "--porcelain")
    subprocess.run([str(installed.lake), "build", "@dep/+Dep"], cwd=producer, env=env, check=True, timeout=45)
    monkeypatch.setattr(pool.trash, "trash", recycle_fixture)
    exported = prepare.prepare(producer, env, account=False)["package_pool"]["packages"]["dep"]
    assert exported["publication"]["status"] == "published", exported
    loaded = prepare.prepare(consumer, env, account=False)["package_pool"]["packages"]["dep"]
    assert loaded["status"] == "pool_seed_hit", loaded
    subprocess.run([str(installed.lake), "--no-build", "--rehash", "lean", "App.lean"],
                   cwd=consumer, env=env, check=True, timeout=45)
    assert hashlib.sha256((producer / ".lake/packages/dep/.lake/build/lib/lean/Dep.olean").read_bytes()).digest() == (
        hashlib.sha256((consumer / ".lake/packages/dep/.lake/build/lib/lean/Dep.olean").read_bytes()).digest())
