"""No network, runner mutation or Actions token is required by these tests."""

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("check_ci_route", ROOT / "scripts/check_ci_route.py")
route = importlib.util.module_from_spec(spec)
spec.loader.exec_module(route)
ROLE = list(route.LABELS)
TRUSTED = {"full_name": route.STAGING, "private": True, "fork": False}


def workflow(name):
    return yaml.load(
        (ROOT / ".github/workflows" / f"{name}.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader
    )


def test_routes_are_static_private_and_role_scoped_without_changing_the_matrix():
    # Exact guards: evaluate only literal arrays, never a repository variable.
    staging = (
        "github.repository == 'quantum-atlas-ai/qatlib-tools-staging' && "
        "github.event.repository.private && !github.event.repository.fork"
    )
    same_repo = (
        " && (github.event_name != 'pull_request' || "
        "github.event.pull_request.head.repo.full_name == github.repository)"
    )
    role = json.dumps(ROLE, separators=(",", ":"))
    for name, job in (("ci", "test"), ("ci", "wheel-smoke"), ("docs-check", "build"), ("docs", "build")):
        config = workflow(name)
        runner = config["jobs"][job]["runs-on"]
        guard = staging + (same_repo if name != "docs" else "")
        hosted = """'["ubuntu-latest"]'"""
        if job == "wheel-smoke":
            guard = "matrix.runner == 'ubuntu-latest' && " + guard
            hosted = """format('["{0}"]', matrix.runner)"""
        assert runner == "$" + "{{ fromJSON(" + guard + " && '" + role + "' || " + hosted + ") }}"
        assert "vars." not in runner
        if name != "docs":
            assert config["permissions"] == {"contents": "read"}
            assert config["on"]["pull_request"] == {"branches": ["main"]}
            assert (
                config["concurrency"]["cancel-in-progress"]
                == "$" + "{{ github.event_name == 'pull_request' }}"
            )
            assert "github.event.pull_request.number || github.run_id" in config["concurrency"]["group"]
    assert workflow("docs-check")["jobs"]["build"]["strategy"]["matrix"] == {"clean-urls": ["true", "false"]}
    assert workflow("docs")["jobs"]["deploy"]["runs-on"] == "ubuntu-latest"
    assert set(workflow("ci")["jobs"]) == {"test", "wheel-smoke", "windows-test"}


def node(ident, status="online", busy=False, tags=ROLE):
    return {"id": ident, "status": status, "busy": busy, "labels": list(tags)}


def queue(**changes):
    return dict(
        {
            "id": 10,
            "run_id": 88,
            "run_attempt": 2,
            "workflow": ".github/workflows/ci.yml",
            "name": "test",
            "status": "queued",
            "labels": ROLE,
            "event": "pull_request",
            "same_repo": True,
            "runner_id": 0,
            "created_at": "2026-01-02T00:00:00Z",
            "started_at": "2026-01-02T00:00:00Z",
        },
        **changes,
    )


def sample(runners=None, jobs=()):
    return {
        "captured_at": "2026-01-02T00:10:00Z",
        "repository": dict(TRUSTED),
        "variable": {"value": json.dumps(ROLE)},
        "runners": [node(1), node(2)] if runners is None else runners,
        "jobs": list(jobs),
    }


def test_role_health_is_not_a_machine_name_or_label_order():
    fleet = [
        node(1, tags=list(reversed(ROLE)) + ["extra"]),
        node(2, tags=[s.lower() for s in ROLE]),
        node(3, tags=ROLE[:-1]),
    ]
    result = route.diagnose(sample(fleet))
    assert result["status"] == "healthy"
    assert result["role"]["online"] == [1, 2]
    single = route.diagnose(sample([node(22), node(23, "offline")]))
    assert single["risks"] == ["single-online-runner"] and single["status"] == "degraded"
    busy = route.diagnose(sample([node(22, busy=True), node(23, busy=True)]))
    assert busy["role"]["state"] == "busy" and busy["status"] == "degraded"
    offline = route.diagnose(sample([node(22, "offline")]))
    assert offline["status"] == "blocked" and offline["role"]["state"] == "offline"
    mismatch = route.diagnose(sample([node(22, tags=ROLE[:-1])]))
    assert mismatch["status"] == "blocked" and mismatch["role"]["state"] == "no-matching-labels"


@pytest.mark.parametrize(
    ("raw", "state"),
    [
        ("", "unset"),
        ("bad-json", "invalid"),
        ("[]", "invalid"),
        ('"self-hosted"', "invalid"),
        ("[false]", "invalid"),
        ('["Linux","linux"]', "invalid"),
        ('["self-hosted","Linux","X64","workstation"]', "non-role"),
        ('["ubuntu-latest"]', "non-role"),
        (json.dumps(ROLE[::-1]), "role"),
    ],
)
def test_malformed_or_machine_specific_variable_never_selects_a_runner(raw, state):
    data = sample()
    data["variable"]["value"] = raw
    out = route.diagnose(data)
    assert out["legacy_variable"] == state
    assert out["required_labels"] == ROLE
    assert out["role"]["idle"] == [1, 2]
    assert out["status"] == ("degraded" if state in {"invalid", "non-role"} else "healthy")


def test_queue_is_per_attempt_and_matches_real_job_labels():
    old = ROLE[:-1] + ["only-offline-machine"]
    data = sample(
        [node(1), node(2), node(3, "offline", tags=old)],
        [
            queue(labels=old),
            queue(id=11, status="in_progress", runner_id=1),
            queue(id=12, status="completed"),
            queue(id=13, labels=["windows-latest"], created_at="2026-01-02T00:09:00Z"),
            queue(id=14, labels=["macos-15"], created_at="2026-01-02T00:09:00Z"),
        ],
    )
    report = route.diagnose(data)
    assert report["status"] == "blocked" and report["blocked"] == ["job 10: offline"]
    assert len(report["queued"]) == 3 and len(report["in_progress"]) == 1
    assert report["queued"][0]["queued_seconds"] == 600
    assert report["queued"][0]["pool"]["matching"] == [3]
    assert "job 10: long-queue" in report["risks"]
    assert "job 10: long-queue" not in route.diagnose(data, 11)["risks"]


@pytest.mark.parametrize(
    "repository,same",
    [
        (dict(TRUSTED, private=False), True),
        (dict(TRUSTED, fork=True), True),
        (dict(TRUSTED, full_name="other/repo"), True),
        (TRUSTED, False),
    ],
)
def test_public_and_fork_jobs_are_hosted(repository, same):
    data = sample(jobs=[queue(same_repo=same, labels=["ubuntu-latest"])])
    data["repository"] = repository
    report = route.diagnose(data, 11)
    assert report["status"] == "healthy"
    assert report["queued"][0]["expected"] == "github-hosted"
    data["jobs"][0]["labels"] = ROLE
    assert "job 10: unexpected-self-hosted" in route.diagnose(data)["blocked"]


def test_unreadable_runner_inventory_or_unknown_age_is_not_green():
    data = sample(jobs=[queue(created_at=None)])
    assert route.diagnose(data)["status"] == "unknown"
    data["runners"] = None
    assert route.diagnose(data)["status"] == "unknown"
    with pytest.raises(ValueError, match="duplicate"):
        route.diagnose(sample([node(1), node(1)]))


def test_live_path_uses_only_paginated_get_and_preserves_queued_siblings(monkeypatch):
    calls = []
    run = {
        "path": ".github/workflows/ci.yml",
        "id": 88,
        "event": "pull_request",
        "run_attempt": 2,
        "head_repository": TRUSTED,
    }

    def fake(cmd, **opts):
        assert cmd[:4] == ["gh", "api", "--method", "GET"]
        path = cmd[4]
        calls.append(path)

        def success(body):
            return subprocess.CompletedProcess(cmd, 0, json.dumps(body), "")

        if path.endswith(route.STAGING):
            return success(TRUSTED)
        if path.endswith(route.VARIABLE):
            return success({"value": "not valid JSON"})
        assert cmd[5:] == ["--paginate", "--slurp"]
        if "/runners?" in path:
            n = node(1)
            n["labels"] = [{"name": s} for s in ROLE]
            return success([{"total_count": 2, "runners": [n]}, {"total_count": 2, "runners": [node(2)]}])
        if "status=queued" in path:
            return success([{"total_count": 0, "workflow_runs": []}])
        if "status=in_progress" in path:
            return success([{"total_count": 1, "workflow_runs": [run]}])
        assert path.endswith("88/jobs?filter=latest&per_page=100")
        return success([{"total_count": 2, "jobs": [queue(), queue(id=11, status="in_progress")]}])

    monkeypatch.setattr(route.subprocess, "run", fake)
    data = route.collect(route.STAGING)
    assert not data["errors"] and len(data["runners"]) == len(data["jobs"]) == 2
    assert len(calls) == 6 and data["legacy_variable"] == "invalid"
    assert "not valid JSON" not in json.dumps(data)


def test_partial_api_response_is_unknown_and_never_leaks_response(monkeypatch):
    def api(path, field=None):
        if field == "runners":
            raise RuntimeError("HTTP 403")
        if path.endswith(route.VARIABLE):
            raise RuntimeError("HTTP 404")
        return [] if field else TRUSTED

    monkeypatch.setattr(route, "get", api)
    out = route.diagnose(route.collect(route.STAGING))
    assert out["status"] == "unknown" and "runners: HTTP 403" in out["incomplete"]
    assert out["legacy_variable"] == "absent-or-unreadable"


def test_limit_and_credential_errors(monkeypatch):
    cmd = []
    monkeypatch.setattr(
        route.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(cmd, 0, '[{"total_count":2,"jobs":[{"id":1}]}]', ""),
    )
    with pytest.raises(RuntimeError, match="incomplete"):
        route.get("dummy", "jobs")
    monkeypatch.setattr(
        route.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(cmd, 1, "sensitive", "sensitive HTTP 403"),
    )
    with pytest.raises(RuntimeError) as problem:
        route.get("dummy")
    assert str(problem.value) == "HTTP 403"


def test_snapshot_replay_never_invokes_gh(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(route, "collect", lambda repo: pytest.fail("network on replay"))
    path = tmp_path / "sample.json"
    for fleet, rc in [([node(1), node(2)], 0), ([node(1)], 1), ([], 2)]:
        path.write_text(json.dumps(sample(fleet)), encoding="utf-8")
        assert route.main(["--input", str(path)]) == rc
        assert route.CODES[json.loads(capsys.readouterr().out)["status"]] == rc
    path.write_text("not json", encoding="utf-8")
    assert route.main(["--input", str(path)]) == 3
    assert json.loads(capsys.readouterr().out)["status"] == "unknown"


def test_checkout_age_uses_the_current_step_not_job_or_queue_age():
    job = queue(status="in_progress", runner_id=1)
    step = {"name": "Run actions/checkout@v4", "number": 2, "status": "in_progress",
            "started_at": "2026-01-02T00:08:00Z"}
    job["active_step"] = route.active_step({"steps": [step]})
    data = sample(jobs=[job])
    report = route.diagnose(data)
    assert report["status"] == "degraded" and report["queued"] == []
    assert report["risks"] == ["job 10: long-checkout"]
    assert report["in_progress"][0]["active_step"] == {"kind": "checkout", "number": 2, "seconds": 120}
    assert route.diagnose(data, threshold=1, checkout_minutes=3)["status"] == "healthy"
    with pytest.raises(ValueError, match="checkout threshold"):
        route.diagnose(data, checkout_minutes=0)
    job["active_step"]["started_at"] = "2026-01-02T00:11:00Z"
    assert route.diagnose(data)["status"] == "unknown"
    job.pop("active_step")
    assert route.diagnose(data)["status"] == "healthy"


def test_only_export_allowlisted_active_step_categories():
    step = {"name": "Run actions/checkout@" + "a"*40, "number": 3,
            "status": "in_progress", "started_at": "2026-01-02T00:01:00Z"}
    assert route.active_step({"steps": [step]})["kind"] == "checkout"
    assert route.active_step({"steps": [dict(step, status="completed")]}) is None
    assert route.active_step({"steps": []}) is None
    assert route.active_step({"steps": [step, step]}) is None
    hidden = route.active_step({"steps": [dict(step, name="Run echo sensitive-details")]})
    assert hidden["kind"] == "other" and "sensitive-details" not in json.dumps(hidden)
    test_step = route.active_step({"steps": [dict(step, name="Run tests")]})
    job = queue(status="in_progress", runner_id=1, active_step=test_step)
    assert route.diagnose(sample(jobs=[job]))["status"] == "healthy"


def test_low_speed_budget_is_local_to_checkout_in_role_jobs():
    for workflow_name, name in [("ci", "test"), ("ci", "wheel-smoke"),
                                ("docs-check", "build"), ("docs", "build")]:
        config = workflow(workflow_name)
        job = config["jobs"][name]
        [checkout] = [s for s in job["steps"] if s.get("uses", "").startswith("actions/checkout@")]
        assert checkout["env"] == {"GIT_HTTP_LOW_SPEED_LIMIT": "1", "GIT_HTTP_LOW_SPEED_TIME": "45"}
        assert checkout["timeout-minutes"] == "5"
        assert checkout["with"]["persist-credentials"] == "false"
        for obj in [config, job, *job["steps"]]:
            if obj is not checkout:
                assert not any(k.startswith("GIT_HTTP_") for k in obj.get("env", {}))
