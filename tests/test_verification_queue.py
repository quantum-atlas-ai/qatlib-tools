"""Durable admission and completion semantics of the internal verifier."""
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
import pytest

from qatlib.verifier.queue import Queue, RequestError

REV = "a" * 40
FILES = {"Paper/Support.lean": "theorem a : True := True.intro",
         "Paper/Result.lean": "import Paper.Support"}


def test_idempotency_owner_quotas_and_version_rollback(tmp_path):
    q = Queue(tmp_path / "queue.db", capacity=3, per_owner=2)
    job = q.submit("a", "key", REV, FILES)
    assert q.submit("a", "key", REV, dict(reversed(FILES.items()))) == job
    with pytest.raises(RequestError) as err:
        q.get("b", job)
    assert err.value.status == 404
    with pytest.raises(RequestError) as err:
        q.submit("a", "key", "b" * 40, FILES)
    assert err.value.status == 409
    q.submit("a", "next", "b" * 40, FILES)
    with pytest.raises(RequestError) as err:
        q.submit("a", "new", REV, FILES)
    assert err.value.status == 429
    q.submit("b", "one", REV, FILES)
    with pytest.raises(RequestError) as err:
        q.submit("c", "two", REV, FILES)
    assert err.value.status == 503
    assert [q.claim(lease_seconds=60)["revision"] for _ in range(3)] == [REV, REV, "b" * 40]


def test_restart_and_stale_results(tmp_path):
    db = tmp_path / "queue.db"
    q = Queue(db)
    job = q.submit("a", "one", REV, FILES)
    with patch("qatlib.verifier.queue.time.time", return_value=1000):
        first = q.claim(lease_seconds=30)
    after = Queue(db)
    with patch("qatlib.verifier.queue.time.time", return_value=1030):
        assert not after.finish(job, first["lease"], "passed", {})
        retry = after.claim(lease_seconds=60)
        assert retry["id"] == job and retry["attempt"] == 2 and retry["files"] == FILES
        assert not q.finish(job, first["lease"], "passed", {})
        assert after.finish(job, retry["lease"], "failed", {"module": "Paper.Result"})
        assert not after.finish(job, retry["lease"], "passed", {})
    assert after.get("a", job)["result"] == {"module":"Paper.Result"}
    assert after.submit("a", "one", REV, FILES) == job


def test_concurrent_duplicate_admission_and_claim(tmp_path):
    q = Queue(tmp_path / "queue.db")
    with ThreadPoolExecutor(8) as pool:
        ids = list(pool.map(lambda n: q.submit("alice", "task", REV, FILES), range(15)))
        claimed = list(pool.map(lambda n: q.claim(lease_seconds=60), range(15)))
    assert len(set(ids)) == 1 and sum(x is not None for x in claimed) == 1


@pytest.mark.parametrize("path", ["../X.lean", "/X.lean", "Paper//X.lean", "X.md"])
def test_invalid_paths(tmp_path, path):
    with pytest.raises(RequestError) as err:
        Queue(tmp_path / "queue.db").submit("a", "test", REV, {path:"input"})
    assert err.value.status == 400


def test_workers_drain_only_their_installed_revision(tmp_path):
    db = tmp_path / "queue.db"
    old, new = "a" * 40, "b" * 40
    queue = Queue(db)
    first = queue.submit("alice", "before", old, FILES)
    second = queue.submit("alice", "after", new, FILES, accepted_revisions={new})
    assert queue.submit("alice", "before", old, FILES, accepted_revisions={new}) == first
    with pytest.raises(RequestError) as exc:
        queue.submit("alice", "later-old", old, FILES, accepted_revisions={new})
    assert exc.value.status == 422
    new_worker = Queue(db)
    job = new_worker.claim(lease_seconds=60, revision=new)
    assert job["id"] == second
    assert new_worker.finish(second, job["lease"], "passed", {"revision": new})
    assert new_worker.claim(lease_seconds=60, revision=new) is None
    assert queue.get("alice", first)["state"] == "queued"
    old_worker = Queue(db)
    job = old_worker.claim(lease_seconds=60, revision=old)
    assert job["id"] == first
    assert old_worker.finish(first, job["lease"], "passed", {"revision": old})
    assert old_worker.get("alice", second)["revision"] == new
