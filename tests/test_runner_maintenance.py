import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import pytest

from qatlib.cli import main
from qatlib.env import ci_phase, runner_maintenance as maintenance, runner_ops


LINUX = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux Runner maintenance")
CHECK_IDENTITY = maintenance._identity


@pytest.fixture
def lane(tmp_path, monkeypatch):
    previous_umask = os.umask(0o077)
    try:
        yield setup_lane(tmp_path, monkeypatch)
    finally:
        os.umask(previous_umask)


def setup_lane(tmp_path, monkeypatch):
    root = tmp_path / "private-job-path"
    root.mkdir(mode=0o700)
    status = tmp_path / "observer"
    status.mkdir(mode=0o700)
    trash = tmp_path / "mock-trash"
    trash.mkdir()
    for name in ("doc", "cache", "tmp"):
        (root / name).mkdir(mode=0o700)
    (root / "cache" / "checkpoints").mkdir(mode=0o700)
    path = tmp_path / "config.toml"
    path.write_text(f"""
schema_version = 1
mode = "user"
tenant_id = "tenant"
unit_prefix = "demo"
qatlib_executable = "/usr/bin/false"
status_dir = "{status}"
runner_uid = {os.geteuid() if hasattr(os, "geteuid") else 1000}
[maintenance]
lane_root = "{root}"
activity_lock = "{root}/.activity.lock"
coordination = "managed"
doc_index = "{root}/doc"
lake_cache = "{root}/cache"
tmp = "{root}/tmp"
[maintenance.storage_policy.doc_index]
max_age_s = 60
[maintenance.storage_policy.checkpoints]
max_age_s = 60
[maintenance.storage_policy.tmp]
max_age_s = 60
min_age_s = 60
""")
    monkeypatch.setattr(maintenance.trash, "trash", lambda path: path.rename(trash / path.name))
    monkeypatch.setattr(maintenance, "_runner_processes", lambda scan: ())
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        monkeypatch.setattr(maintenance, "_identity", lambda cfg: (os.geteuid(), None))
    return root, status / "status.json", path, trash


def old(path, value):
    path.write_text(value)
    earlier = time.time() - 2 * 86400
    os.utime(path, (earlier, earlier))
    return path


@LINUX
def test_plan_and_apply_keep_unknowns_and_measure_movement(lane, monkeypatch, capsys):
    root, status, cfg, trash = lane
    docs, cache, tmp = (root / name for name in ("doc", "cache", "tmp"))
    (docs / "files").mkdir()
    (docs / ".source-index-abcdefgh").mkdir()
    stale = [old(docs / f"source-{'a'*64}.json", "TOKEN_EXAMPLE"),
             old(docs / f"dependency-{'b'*64}.json", "/private/another-job"),
             old(docs / "files" / f"{'c'*64}.json", "https://" + "key:password@private.invalid"),
             old(cache / "checkpoints" / f"{'d'*64}.zip", "checkpoint")]
    staging = docs / ".source-index-abcdefgh"
    earlier = time.time() - 2 * 86400
    os.utime(staging, (earlier, earlier))
    stale.append(staging)
    keep = [old(cache / "checkpoints" / "checkpoint-abcdefgh.zip", "possibly partial"),
            old(tmp / "unknown.zip", "foreign"), old(docs / "unknown.json", "foreign")]
    monkeypatch.setenv("TOKEN", "TOKEN_EXAMPLE")
    with maintenance.job_scope({maintenance.ACTIVITY_ENV: str(root / ".activity.lock"),
                                maintenance.TMP_ENV: str(tmp)}, create_temp=True) as env:
        job = Path(env["RUNNER_TEMP"])
        (job / "data").write_text("private argv and other job details")
    old(job / ".completed", "")
    stale.append(job)
    with maintenance.job_scope({maintenance.ACTIVITY_ENV: str(root / ".activity.lock"),
                                maintenance.TMP_ENV: str(tmp)}, create_temp=True) as env:
        keep.append(Path(env["RUNNER_TEMP"]))

    existing = set(root.rglob("*"))
    space = {"total_bytes": 99, "available_bytes": 80, "inodes_available": 30}
    calls = []

    def statvfs_sample(path, settings):
        calls.append(path)
        return space.copy(), False

    monkeypatch.setattr(maintenance, "_space", statvfs_sample)
    code, result = maintenance.maintain(cfg)
    assert code == 0 and result["state"] == "planned"
    assert all(stats["trash_moved_bytes_estimate"] == 0 for stats in result["categories"].values())
    assert set(root.rglob("*")) == existing
    assert not status.exists() and not list(trash.iterdir())
    code, result = maintenance.maintain(cfg, True)
    assert code == 0 and result["state"] == "completed" and result["snapshot_written"]
    assert all((trash / path.name).exists() and not path.exists() for path in stale)
    assert all(path.exists() for path in keep)
    for name, expected in (("doc_index", 4), ("checkpoints", 1), ("tmp", 2)):
        item = result["categories"][name]
        assert item["entries"] == expected
        assert item["logical_bytes"] > 0 and item["allocated_bytes_estimate"] > 0
        assert item["trash_moved_bytes_estimate"] > 0
    assert result["space_before"] == result["space_after"] == space
    assert calls == [root] * 4
    assert status.stat().st_mode & 0o777 == 0o600
    sample = runner_ops.read_snapshot(status)["storage"]["lane"]
    assert sample["available_bytes_before"] == sample["available_bytes"] == 80
    exported = status.read_text() + json.dumps(result) + capsys.readouterr().err
    for secret in ("TOKEN_EXAMPLE", "private-job-path", "/private/another-job", "private.invalid",
                   "password", "argv", str(root), "checkpoint-abcdefgh", "d" * 64):
        assert secret not in exported


@LINUX
def test_deferred_sample_preserves_success_and_guards_new_jobs(lane):
    root, status, cfg, trash = lane
    assert maintenance.maintain(cfg, True)[0] == 0
    succeeded = runner_ops.read_snapshot(status)["maintenance"]["last_success_at"]
    doc = old(root / "doc" / f"source-{'a'*64}.json", "index")
    env = {maintenance.ACTIVITY_ENV: str(root / ".activity.lock")}
    with maintenance.job_scope(env):
        code, result = maintenance.maintain(cfg, True)
        assert code == 75 and result["state"] == "deferred" and result["snapshot_written"]
        assert result["reasons"][0] == "maintenance_busy"
    saved = runner_ops.read_snapshot(status)
    assert saved["maintenance"]["last_success_at"] == succeeded
    assert saved["maintenance"]["state"] == "deferred"
    assert doc.is_file() and not list(trash.iterdir())
    with maintenance._lock(root / ".activity.lock", os.geteuid(), create=True):
        with pytest.raises(maintenance.Deferred):
            with maintenance.job_scope(env):
                pytest.fail("new job entered during maintenance")


@LINUX
def test_observe_apply_defers_and_doctor_reports_degraded(lane, monkeypatch, capsys):
    root, status, cfg, trash = lane
    cfg.write_text(cfg.read_text().replace('coordination = "managed"', 'coordination = "observe"'))
    monkeypatch.setattr(maintenance, "_space", lambda path, settings: ({}, False))

    assert main(["runner", "maintain", "--config", str(cfg), "--apply", "--json"]) == 75
    result = json.loads(capsys.readouterr().out)["data"]
    assert result["state"] == "deferred" and result["reasons"] == ["coordination_required"]
    assert result["snapshot_written"]
    assert all(category["state"] == "skipped" for category in result["categories"].values())
    assert not (root / ".activity.lock").exists() and not list(trash.iterdir())

    assert main(["runner", "doctor", "--snapshot", str(status), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)["data"]
    assert report["state"] == "degraded" and report["reasons"] == ["coordination_required"]
    assert report["snapshot"]["maintenance"]["state"] == "deferred"


@LINUX
def test_managed_apply_defers_during_external_shared_activity_lock(lane, monkeypatch, capsys):
    root, status, cfg, trash = lane
    monkeypatch.setattr(maintenance, "_space", lambda path, settings: ({}, False))
    activity = root / ".activity.lock"
    activity.touch(mode=0o600)
    script = ("import fcntl, sys\n"
              "with open(sys.argv[1]) as stream:\n"
              "    fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)\n"
              "    print('locked', flush=True)\n"
              "    sys.stdin.read()\n")
    child = subprocess.Popen([sys.executable, "-c", script, str(activity)],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline() == "locked\n"
        assert main(["runner", "maintain", "--config", str(cfg), "--apply", "--json"]) == 75
        result = json.loads(capsys.readouterr().out)["data"]
        assert result["state"] == "deferred" and result["reasons"] == ["maintenance_busy"]
        assert result["snapshot_written"] and not list(trash.iterdir())
        assert runner_ops.read_snapshot(status)["maintenance"]["reason"] == "maintenance_busy"
    finally:
        child.communicate(timeout=5)
    assert child.returncode == 0


@LINUX
def test_active_lake_and_cache_lock_defer(lane, monkeypatch):
    root, status, cfg, _ = lane
    with maintenance._lock(root / "cache" / ".fetch.lock", os.geteuid(), create=True):
        assert maintenance.maintain(cfg, True)[0] == 75
    script = ("from pathlib import Path; import time; Path('/proc/self/comm').write_text('leanir'); "
              "print('ready', flush=True); time.sleep(20)")
    child = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "ready"
        monkeypatch.setattr(maintenance, "_runner_processes", lambda scan: (Path(f"/proc/{child.pid}"),))
        code, result = maintenance.maintain(cfg, True)
        assert code == 75 and result["reasons"][0] == "active_process"
        assert child.poll() is None
        assert runner_ops.read_snapshot(status)["maintenance"]["reason"] == "active_process"
    finally:
        child.terminate()
        child.communicate(timeout=5)


@LINUX
def test_identity_and_bounds_are_fail_closed(lane, monkeypatch):
    root, status, cfg, trash = lane
    config = cfg.read_text()
    cfg.write_text(config.replace('coordination = "managed"', 'coordination = "observe"'))
    assert maintenance.maintain(cfg, True)[1]["reasons"][0] == "coordination_required"
    assert status.is_file() and not (root / ".activity.lock").exists()
    cfg.write_text(config.replace('coordination = "managed"', 'scan_limit = 1\ncoordination = "managed"'))
    doc = old(root / "doc" / f"source-{'a'*64}.json", "test")
    assert maintenance.maintain(cfg, True)[1]["reasons"][0] == "scan_limit"
    assert doc.is_file() and not list(trash.iterdir())
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    with pytest.raises(runner_ops.RunnerError, match="invalid_identity"):
        CHECK_IDENTITY({"mode": "user"})


@LINUX
def test_cache_gc_keeps_retained_mapping_and_hardlinked_blobs(lane):
    root, _, cfg, trash = lane
    cache = root / "cache"
    objects = cache / "artifacts"
    objects.mkdir()
    maps = cache / "outputs" / "package"
    maps.mkdir(parents=True)
    shared, old_only, hardlinked = (f"{ch*16}.olean" for ch in "abc")
    for name in (shared, old_only, hardlinked):
        old(objects / name, "olean")
    os.link(objects / hardlinked, root / "borrowed")
    old(maps / "old.json", json.dumps({"data": {"i": "key", "o": [shared, old_only]}}))
    old(maps / "borrowed.json", json.dumps({"data": {"i": "key", "o": [hardlinked]}}))
    retained = maps / "new.json"
    retained.write_text(json.dumps({"data": {"i": "key", "o": [shared]}}))
    code, result = maintenance.maintain(cfg, True)
    assert code == 0 and result["categories"]["lake_cache"]["trash_moved_bytes_estimate"] > 0
    assert (trash / old_only).is_file() and (trash / "old.json").is_file()
    assert retained.is_file() and (objects / shared).is_file()
    assert (objects / hardlinked).is_file() and (maps / "borrowed.json").is_file()


@LINUX
def test_completed_temp_is_retained_while_a_process_uses_it(lane, monkeypatch):
    root, _, cfg, trash = lane
    with maintenance.job_scope({maintenance.ACTIVITY_ENV: str(root / ".activity.lock"),
                                maintenance.TMP_ENV: str(root / "tmp")}, create_temp=True) as env:
        path = Path(env["RUNNER_TEMP"])
    old(path / ".completed", "")
    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], cwd=path) as child:
        try:
            monkeypatch.setattr(maintenance, "_runner_processes", lambda scan: (Path(f"/proc/{child.pid}"),))
            code, result = maintenance.maintain(cfg, True)
            assert code == 0 and result["categories"]["tmp"]["state"] == "incomplete"
            assert path.is_dir() and not list(trash.iterdir())
        finally:
            child.terminate()
    assert maintenance.maintain(cfg, True)[0] == 0
    assert not path.exists()


@LINUX
def test_trash_failure_preserves_partial_receipt(lane, monkeypatch):
    root, status, cfg, trash = lane
    one = old(root / "doc" / f"source-{'a'*64}.json", "first")
    two = old(root / "doc" / f"source-{'b'*64}.json", "second")

    def move(path):
        if path == two:
            raise maintenance.trash.TrashError("raw details /secret/path token=EXAMPLE")
        path.rename(trash / path.name)

    monkeypatch.setattr(maintenance.trash, "trash", move)
    code, result = maintenance.maintain(cfg, True)
    assert code == 1 and result["reasons"][0] == "trash_failed"
    assert not one.exists() and two.exists() and result["snapshot_written"]
    assert result["categories"]["doc_index"]["trash_moved_bytes_estimate"] > 0
    assert "EXAMPLE" not in status.read_text() + json.dumps(result)


def test_phase_uses_bounded_tail_and_only_emits_summary(tmp_path, capsys):
    limit = ci_phase.LOG_LIMIT
    seen = []
    command = [sys.executable, "-c", f"import sys; sys.stdout.buffer.write(b'EXAMPLE' * {limit} + b'\\nlast\\n')"]
    result = ci_phase.run_phase("checkout", command, cwd=tmp_path, timeout=15,
                                observe=lambda stream: seen.append(stream.read()) or {})
    assert result["outcome"] == "success"
    assert result["output_truncated"] and result["output_bytes"] == 7 * limit + 6
    assert seen == [b"last\n"]
    assert "EXAMPLE" not in capsys.readouterr().err + json.dumps(result)
    assert not list(tmp_path.iterdir())


@LINUX
@pytest.mark.parametrize("cancel", [False, True])
def test_phase_reaps_detached_children_on_timeout_or_cancel(tmp_path, cancel):
    program = """
import os, time
from pathlib import Path
if not os.fork():
    os.setsid()
    if not os.fork():
        Path('detached.pid').write_text(str(os.getpid()))
        time.sleep(30)
    os._exit(0)
time.sleep(30)
"""
    process = subprocess.Popen([sys.executable, "-m", "qatlib.env.ci_phase", "checkout", "--timeout",
                                "10" if cancel else "1.5", "--cwd", str(tmp_path), "--",
                                sys.executable, "-c", program], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    marker = tmp_path / "detached.pid"
    try:
        until = time.monotonic() + 5
        while not marker.exists() and process.poll() is None and time.monotonic() < until:
            time.sleep(0.02)
        assert marker.is_file()
        pid = int(marker.read_text())
        if cancel:
            process.send_signal(signal.SIGTERM)
        out, err = process.communicate(timeout=8)
        assert process.returncode == (130 if cancel else 124), err.decode()
        assert json.loads(out)["outcome"] == ("interrupted" if cancel else "timeout")
        assert not Path(f"/proc/{pid}").exists()
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate(timeout=5)
