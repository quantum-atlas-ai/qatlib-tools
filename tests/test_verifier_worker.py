import hashlib
from pathlib import Path

import pytest

from qatlib.verifier import submission, worker
from qatlib.verifier.queue import Queue, RequestError, encode_files


REVISION = "a" * 40
IMAGE = "sha256:" + "c" * 64


def test_submission_builds_every_module_in_a_separate_source_tree(tmp_path, monkeypatch):
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    (snapshot / "revision").write_text(REVISION)
    (snapshot / "lakefile.toml").write_text('name = "Snapshot"')
    (snapshot / "lean-toolchain").write_text("leanprover/lean4:v4.35.0")
    work = tmp_path / "work"
    work.mkdir()
    files = {"Paper/Main.lean": "module\n", "Extra.lean": "module\n", "lakefile.lean": "-- source only"}
    job = {"revision": REVISION, "digest": hashlib.sha256(encode_files(files)).hexdigest(), "files": files}
    calls = []
    monkeypatch.setattr(submission, "check", lambda modules, consumers: calls.append(modules) or 0)
    assert submission.run(job, snapshot, work) == 0
    assert calls == [["Paper.Main", "Extra", "lakefile"]]
    assert not (work / "lakefile.lean").exists()
    assert (work / "src/lakefile.lean").read_text() == "-- source only"
    with pytest.raises(ValueError, match="digest"):
        submission.run({**job, "digest": "changed"}, snapshot, work)
    with pytest.raises(ValueError, match="revision"):
        submission.run({**job, "revision": "b" * 40}, snapshot, work)
    (snapshot / ".lake/build/lib/lean/Paper").mkdir(parents=True)
    with pytest.raises(RequestError, match="shadows"):
        submission.run(job, snapshot, work)


def test_worker_filters_revision_and_requires_collector_consumer(tmp_path, monkeypatch):
    db = tmp_path / "queue.db"
    queue = Queue(db)
    files = {"Paper.lean": "module\n"}
    other = queue.submit("other", "old", "b" * 40, files)
    first = queue.submit("agent", "new", REVISION, files)
    calls = []
    def verify(job, image, **options):
        calls.append((job["id"], image, options["consumer"]))
        return "passed", {"assigned_consumer": True}
    monkeypatch.setattr(worker, "verify", verify)
    args = dict(timeout=5, memory_mib=256, consumers=tmp_path)
    assert worker.work_once(queue, REVISION, IMAGE, **args)
    assert queue.get("agent", first)["state"] == "error"
    assert calls == []
    digest = hashlib.sha256(encode_files(files)).hexdigest()
    consumer = tmp_path / (digest + ".lean")
    consumer.write_text("module\n")
    second = queue.submit("agent", "another", REVISION, files)
    assert worker.work_once(queue, REVISION, IMAGE, **args)
    assert calls == [(second, IMAGE, consumer)]
    assert Queue(db).get("agent", second)["state"] == "passed"
    assert Queue(db).get("other", other)["state"] == "queued"
    assert not worker.work_once(queue, REVISION, IMAGE, **args)
