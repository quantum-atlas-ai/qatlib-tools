import json
import os
from types import SimpleNamespace

import pytest

from qatlib.env import pool, resources, workspace
from qatlib.env.resource_summary import collect_resource_summary
from qatlib.locations import pool_paths


@pytest.fixture
def pool_environment(tmp_path, monkeypatch):
    host = resources.HostResources(
        440 * resources.GIB, 300 * resources.GIB, 128, 96, 100 * resources.GIB,
        limits={"cgroups": [{"memory.max": 212 * resources.GIB}]},
    )
    monkeypatch.setattr(resources, "probe_resources", lambda: host)
    return {"HOME": str(tmp_path), "XDG_STATE_HOME": str(tmp_path / "state")}


@pytest.mark.parametrize(("settings", "budget_mib", "budget_cpu"), [
    ({}, 212 * 1024, 96),
    ({"QATLIB_POOL_CPU": "32"}, 212 * 1024, 32),
    ({"QATLIB_POOL_BUDGET_MIB": "65536"}, 65536, 96),
])
def test_pool_scope_uses_resolved_defaults_per_dimension(tmp_path, pool_environment, settings,
                                                        budget_mib, budget_cpu):
    env = {**pool_environment, **settings, "QATLIB_MEMORY_BUDGET": str(28 * resources.GIB),
           "QATLIB_JOBS": "8"}
    ledger = pool_paths(env)[2] / "ledger.json"

    with workspace._pool_scope(env, building=True, project=tmp_path):
        data = json.loads(ledger.read_text(encoding="utf-8"))
        assert data["limits"] == {"memory_mib": budget_mib, "cpu": budget_cpu}
        assert data["leases"][0]["memory_mib"] == 28 * 1024
        assert data["leases"][0]["cpu"] == 8


def test_pool_scope_respects_config_layers_and_environment_aliases(tmp_path, pool_environment, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    (project / "qatlib-env.toml").write_text("local_pool_mib = 32768\nlocal_pool_cpu = 16\n", encoding="utf-8")
    (project / ".qatlib-env.local.toml").write_text("local_pool_mib = 49152\nlocal_pool_cpu = 24\n", encoding="utf-8")
    env = {**pool_environment, "QATLAS_POOL_CPU": "32"}
    monkeypatch.chdir(project)

    with workspace._pool_scope(env, building=True):
        ledger = pool_paths(env)[2] / "ledger.json"
        assert json.loads(ledger.read_text(encoding="utf-8"))["limits"] == {"memory_mib": 49152, "cpu": 32}


def test_resource_summary_resolves_pool_defaults_without_writing_ledger(tmp_path, pool_environment):
    summary = collect_resource_summary(tmp_path, pool_environment)
    assert summary["compile_pool"]["memory_budget_bytes"] == 212 * resources.GIB
    assert summary["compile_pool"]["cpu_budget"] == 96
    assert not pool_paths(pool_environment)[2].exists()


def test_pool_restores_remaining_lease_limits_on_release(tmp_path):
    low = pool.Pool(state_dir=tmp_path, budget_mib=8192, budget_cpu=4)
    high = pool.Pool(state_dir=tmp_path, budget_mib=32768, budget_cpu=32)
    first = low.acquire(2048)
    second = high.acquire(2048)

    data = json.loads(high.ledger.read_text(encoding="utf-8"))
    assert data["limits"] == {"memory_mib": 8192, "cpu": 4}
    assert data["lease_limits"][second.token] == {"memory_mib": 32768, "cpu": 32}
    with pytest.raises(pool.PoolBusyError):
        high.acquire(2048, 8)
    with pytest.raises(pool.PoolBusyError):
        high.acquire(8192)

    low.release(first)
    data = json.loads(high.ledger.read_text(encoding="utf-8"))
    assert data["limits"] == {"memory_mib": 32768, "cpu": 32}
    assert [row["token"] for row in data["leases"]] == [second.token]
    third = high.acquire(8192, 8)
    high.release(second)
    high.release(third)
    data = json.loads(high.ledger.read_text(encoding="utf-8"))
    assert data["leases"] == []
    assert "limits" not in data
    assert "lease_limits" not in data


@pytest.mark.parametrize("operation", ["acquire", "busy", "heartbeat", "expired_heartbeat", "prune"])
def test_pool_restores_remaining_lease_limits_on_reap(tmp_path, monkeypatch, operation):
    now = 100
    monkeypatch.setattr(pool, "time", SimpleNamespace(time=lambda: now))
    low = pool.Pool(state_dir=tmp_path, budget_mib=8192, budget_cpu=4, ttl=10)
    high = pool.Pool(state_dir=tmp_path, budget_mib=32768, budget_cpu=32, ttl=10)
    first = low.acquire(2048)
    now = 105
    second = high.acquire(2048)
    now = 111

    if operation == "acquire":
        high.acquire(8192, 8)
    elif operation == "busy":
        with pytest.raises(pool.PoolBusyError):
            high.acquire(2048, 32)
    elif operation == "heartbeat":
        high.heartbeat(second)
    elif operation == "expired_heartbeat":
        with pytest.raises(RuntimeError, match="no longer active"):
            low.heartbeat(first)
    else:
        before = high.ledger.read_bytes()
        preview = high.status(read_only=True)
        assert preview["budget_cpu"] == 32 and preview["budget_mib"] == 32768
        assert len(preview["leases"]) == 1 and "token" not in preview["leases"][0]
        assert high.ledger.read_bytes() == before
        high.prune()

    data = json.loads(high.ledger.read_text(encoding="utf-8"))
    tokens = [row["token"] for row in data["leases"]]
    assert first.token not in tokens and second.token in tokens
    assert set(data["lease_limits"]) == set(tokens)
    assert data["limits"] == {"memory_mib": 32768, "cpu": 32}
    if operation != "acquire":
        high.acquire(8192, 8)


def test_legacy_lease_keeps_prior_limits_until_it_leaves(tmp_path, monkeypatch):
    monkeypatch.setattr(pool, "time", SimpleNamespace(time=lambda: 100))
    high = pool.Pool(state_dir=tmp_path, budget_mib=32768, budget_cpu=32)
    old = {"token": "legacy", "pid": os.getpid(), "start_identity": "fixture", "heartbeat": 100,
           "memory_mib": 2048, "cpu": 1, "owner": "legacy"}
    high.ledger.write_text(json.dumps({"schema_version": 1, "limits": {"memory_mib": 8192, "cpu": 4},
                                       "leases": [old]}), encoding="utf-8")

    before = high.ledger.read_bytes()
    preview = high.status(read_only=True)
    assert preview["schema_version"] == 1
    assert preview["budget_cpu"] == 4 and preview["budget_mib"] == 8192
    assert preview["leases"] == [{key: value for key, value in old.items() if key != "token"}]
    assert high.ledger.read_bytes() == before
    with pytest.raises(pool.PoolBusyError):
        high.acquire(8192, 8)

    high.acquire(2048)
    data = json.loads(high.ledger.read_text(encoding="utf-8"))
    assert data["leases"][0] == old
    assert data["lease_limits"][old["token"]] == {"memory_mib": 8192, "cpu": 4}
    smaller = pool.Pool(state_dir=tmp_path, budget_mib=7168, budget_cpu=3)
    third = smaller.acquire(2048)
    smaller.release(third)
    data = json.loads(high.ledger.read_text(encoding="utf-8"))
    assert data["schema_version"] == 1
    assert data["limits"] == {"memory_mib": 8192, "cpu": 4}
    high.release(pool.Lease(**old))
    data = json.loads(high.ledger.read_text(encoding="utf-8"))
    assert data["limits"] == {"memory_mib": 32768, "cpu": 32}
    high.acquire(8192, 8)
