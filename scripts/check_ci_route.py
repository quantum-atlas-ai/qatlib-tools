"""Read-only queue and runner diagnosis for this repository's CI.

The monitor runs outside Actions. It never submits a job, changes a variable,
modifies a runner or switches a private workload to GitHub-hosted resources.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

STAGING = "quantum-atlas-ai/qatlib-tools-staging"
LABELS = ("self-hosted", "Linux", "X64", "qatlas-tools-staging")
VARIABLE = "QATLIB_TOOLS_TEST_RUNNERS"
WORKFLOWS = {".github/workflows/" + name + ".yml" for name in ("ci", "docs", "docs-check")}
CODES = {"healthy": 0, "degraded": 1, "blocked": 2, "unknown": 3}


def timestamp(value):
    dt = datetime.fromisoformat(value)
    if not dt.tzinfo:
        raise ValueError("timestamps must include a timezone")
    return dt


def labels(raw):
    if not isinstance(raw, list):
        raise TypeError("expected a list of runner labels")
    names = [obj["name"] if isinstance(obj, dict) else obj for obj in raw]
    if not all(isinstance(s, str) and s.strip() and s == s.strip() for s in names):
        raise ValueError("invalid runner label")
    return names


def key(names):
    return {s.casefold() for s in names}


def self_hosted(repo):
    return repo["full_name"].casefold() == STAGING and repo["private"] is True and repo["fork"] is False


def legacy(value):
    """Never echo free-form variable contents into the report."""
    if value is None:
        return "absent-or-unreadable"
    if not value:
        return "unset"
    try:
        items = labels(json.loads(value))
    except (ValueError, TypeError, KeyError):
        return "invalid"
    if len(items) != len(key(items)) or not items:
        return "invalid"
    return "role" if key(items) == key(LABELS) else "non-role"


def pool(runners, requested):
    if runners is None:
        return {"state": "unknown"}
    wanted = key(requested)
    matching, online, idle = [], [], []
    for runner in runners:
        if not wanted.issubset(key(labels(runner["labels"]))):
            continue
        ident = runner["id"]
        matching.append(ident)
        if runner["status"] == "online":
            online.append(ident)
            if runner["busy"] is False:
                idle.append(ident)
    state = (
        "no-matching-labels" if not matching else "offline" if not online else "busy" if not idle else "ready"
    )
    return {"state": state, "matching": sorted(matching), "online": sorted(online), "idle": sorted(idle)}


def get(path, field=None):
    """GET only. Never include credentials or an API response body in error messages."""
    cmd = ["gh", "api", "--method", "GET", path]
    if field:
        cmd += ["--paginate", "--slurp"]
    try:
        result = subprocess.run(cmd, capture_output=True, encoding="utf-8", timeout=45, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(type(exc).__name__) from exc
    if result.returncode:
        code = re.search(r"HTTP (\d+)", result.stderr)
        raise RuntimeError("HTTP " + code[1] if code else "gh api failed")
    payload = json.loads(result.stdout)
    if not field:
        return payload
    if not isinstance(payload, list) or not payload:
        raise RuntimeError("missing response pages")
    rows = [row for page in payload for row in page[field]]
    if any(p["total_count"] != len(rows) for p in payload) or len({r["id"] for r in rows}) != len(rows):
        raise RuntimeError("incomplete or changing page set")
    return rows


def active_step(job):
    """Keep timing and a fixed category only. Step names may include command text."""
    current = [s for s in job.get("steps") or [] if s.get("status") == "in_progress"]
    if len(current) != 1:
        return None
    step = current[0]
    name = step.get("name") or ""
    if re.fullmatch(r"Run actions/checkout@(?:v\d+|[a-f0-9]{40})", name):
        kind = "checkout"
    else:
        kind = {"Set up job": "setup", "Run tests": "test", "Run npm ci": "npm",
                "Run npm run docs:build": "docs"}.get(name, "other")
    return {"kind": kind, "number": step.get("number"), "started_at": step.get("started_at")}


def collect(repo):
    if not re.fullmatch(r"[\w-]+/[A-Za-z0-9_.-]+", repo) or repo.split("/")[-1] in (".", ".."):
        raise ValueError("expected OWNER/REPO")
    base = f"repos/{repo}"
    repository = get(base)
    if repository["full_name"].casefold() != repo.casefold():
        raise ValueError("repository identity changed")
    info = {k: repository[k] for k in ("full_name", "private", "fork")}
    problems, jobs, runs = [], [], {}
    runners, variable = None, "not-used"
    if self_hosted(info):
        try:
            value = get(f"{base}/actions/variables/{VARIABLE}")
            variable = legacy(value["value"])
        except (RuntimeError, ValueError, KeyError):
            variable = "absent-or-unreadable"
        try:
            raw = get(f"{base}/actions/runners?per_page=100", "runners")
            runners = [
                {"id": r["id"], "status": r["status"], "busy": r["busy"], "labels": labels(r["labels"])}
                for r in raw
            ]
        except (RuntimeError, ValueError, KeyError) as error:
            problems.append("runners: " + str(error))
    # A run can be in progress while some of its jobs are still queued.
    # Pending/cancelled workflows and jobs waiting for environment approval
    # are distinct from jobs that have actually reached a runner queue.
    for state in ("queued", "in_progress"):
        try:
            for run in get(f"{base}/actions/runs?status={state}&per_page=100", "workflow_runs"):
                if run["path"] in WORKFLOWS:
                    runs[run["id"]] = run
        except (RuntimeError, ValueError, KeyError) as error:
            problems.append(state + ": " + str(error))
    for run_id, run in sorted(runs.items()):
        try:
            entries = get(f"{base}/actions/runs/{run_id}/jobs?filter=latest&per_page=100", "jobs")
            for job in entries:
                if job["status"] not in ("queued", "in_progress"):
                    continue
                if job["run_attempt"] != run["run_attempt"] or job["run_id"] != run_id:
                    raise RuntimeError("attempt changed")
                origin = (run.get("head_repository") or {}).get("full_name")
                jobs.append(
                    {
                        "id": job["id"],
                        "run_id": run_id,
                        "run_attempt": job["run_attempt"],
                        "workflow": run["path"],
                        "name": job["name"],
                        "status": job["status"],
                        "created_at": job.get("created_at"),
                        "labels": labels(job["labels"]),
                        "event": run["event"],
                        "same_repo": origin and origin.casefold() == repo.casefold(),
                        "runner_id": job.get("runner_id"),
                        "active_step": active_step(job) if job["status"] == "in_progress" else None,
                    }
                )
        except (RuntimeError, ValueError, KeyError) as error:
            problems.append(f"run {run_id}: {error}")
    return {
        "repository": info,
        "captured_at": datetime.now(UTC).isoformat(),
        "legacy_variable": variable,
        "runners": runners,
        "jobs": jobs,
        "errors": problems,
    }


def diagnose(data, threshold=10, checkout_minutes=2):
    if threshold <= 0:
        raise ValueError("queue threshold must be positive")
    if type(checkout_minutes) is not int or checkout_minutes <= 0:
        raise ValueError("checkout threshold must be positive")
    target = data["repository"]
    private = self_hosted(target)
    now = timestamp(data["captured_at"])
    runners = data["runners"]
    if runners is not None:
        seen = set()
        for node in runners:
            if (
                type(node["id"]) is not int
                or node["id"] in seen
                or node["id"] <= 0
                or node["status"] not in ("online", "offline")
                or type(node["busy"]) is not bool
            ):
                raise ValueError("invalid or duplicate runner")
            seen.add(node["id"])
    errors = list(data.get("errors", []))
    problems, risks, waiting, running = [], [], [], []
    role = pool(runners, LABELS) if private else {"state": "github-hosted"}
    if role["state"] in ("no-matching-labels", "offline"):
        problems.append("role-" + role["state"])
    elif role["state"] == "unknown":
        errors.append("runner-inventory-unavailable")
    elif private:
        if len(role["online"]) == 1:
            risks.append("single-online-runner")
        if not role["idle"]:
            risks.append("all-matching-runners-busy")
    old = data.get("legacy_variable", legacy((data.get("variable") or {}).get("value")))
    if private and old in ("invalid", "non-role"):
        risks.append("legacy-variable-" + old)
    for job in data["jobs"]:
        if job["status"] not in ("queued", "in_progress") or job["workflow"] not in WORKFLOWS:
            continue
        tags = labels(job["labels"])
        requested = key(tags)
        if not requested:
            errors.append(f"job {job['id']}: labels unavailable")
            continue
        info = {k: job[k] for k in ("id", "run_id", "run_attempt", "workflow", "name", "status")}
        info["labels"] = tags
        is_pr = job["event"] == "pull_request"
        if is_pr and job.get("same_repo") is None and private:
            errors.append(f"job {job['id']}: PR origin unavailable")
        trusted = private and (not is_pr or job.get("same_repo") is True)
        native = requested in ({"windows-latest"}, {"macos-15"})
        dedicated = "self-hosted" in requested or LABELS[-1] in requested
        info["expected"] = "role" if trusted and not native else "github-hosted"
        if dedicated and not trusted:
            problems.append(f"job {job['id']}: unexpected-self-hosted")
        elif trusted and not native and requested != key(LABELS):
            risks.append(f"job {job['id']}: unexpected-route")
        if job["status"] == "in_progress":
            info["runner_id"] = job.get("runner_id")
            step = job.get("active_step")
            if step:
                kind = step["kind"]
                if kind not in {"setup", "checkout", "test", "npm", "docs", "other"}:
                    raise ValueError("unknown active step category")
                started = step.get("started_at")
                age = (now - timestamp(started)).total_seconds() if started else None
                if age is None or age < 0:
                    errors.append(f"job {job['id']}: step age unavailable")
                    age = None
                elif kind == "checkout" and age >= checkout_minutes * 60:
                    risks.append(f"job {job['id']}: long-checkout")
                info["active_step"] = {"kind": kind, "number": step.get("number"),
                                       "seconds": int(age) if age is not None else None}
            running.append(info)
            continue
        # queued jobs may already have a non-null started_at and runner_id=0.
        # Use job creation, never a run's creation time from an earlier attempt.
        created = job.get("created_at")
        age = int((now - timestamp(created)).total_seconds()) if created else None
        info["queued_seconds"] = age
        if age is None or age < 0:
            errors.append(f"job {job['id']}: queue age unavailable")
        elif age >= threshold * 60:
            risks.append(f"job {job['id']}: long-queue")
        if dedicated or (trusted and not native and requested != {"ubuntu-latest"}):
            details = pool(runners, tags)
            info["pool"] = details
            if details["state"] in ("no-matching-labels", "offline"):
                problems.append(f"job {job['id']}: " + details["state"])
        waiting.append(info)
    status = "blocked" if problems else "unknown" if errors else "degraded" if risks else "healthy"
    return {
        "status": status,
        "repository": target["full_name"],
        "captured_at": data["captured_at"],
        "required_labels": list(LABELS) if private else [],
        "role": role,
        "legacy_variable": old,
        "queue_minutes": threshold,
        "checkout_minutes": checkout_minutes,
        "blocked": problems,
        "risks": risks,
        "incomplete": errors,
        "queued": waiting,
        "in_progress": running,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--repo", default=STAGING, help="repository to read with gh api")
    mode.add_argument("--input", type=Path, help="replay a saved JSON snapshot offline")
    parser.add_argument("--snapshot", action="store_true", help="print replay input instead of the diagnosis")
    parser.add_argument(
        "--queue-minutes", type=int, default=10, help="warn at this many minutes (default 10)"
    )
    parser.add_argument("--checkout-minutes", type=int, default=2,
                        help="warn after this many minutes in checkout, independently of queue age")
    args = parser.parse_args(argv)
    try:
        data = json.loads(args.input.read_bytes()) if args.input else collect(args.repo)
        report = diagnose(data, args.queue_minutes, args.checkout_minutes)
    except (ValueError, TypeError, KeyError, AttributeError, OSError, RuntimeError) as error:
        print(json.dumps({"status": "unknown", "error": str(error)}, ensure_ascii=False))
        return CODES["unknown"]
    print(json.dumps(data if args.snapshot else report, ensure_ascii=False, indent=2, sort_keys=True))
    return 0 if args.snapshot else CODES[report["status"]]


if __name__ == "__main__":
    sys.exit(main())
