import os
from pathlib import Path
import re
import shutil
import subprocess

import pytest
import yaml


WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"


def workflow(name):
    return yaml.load((WORKFLOWS / f"{name}.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


def test_ci_is_read_only_and_keeps_the_daily_test_job():
    ci = workflow("ci")
    assert set(ci["on"]) == {"pull_request", "push", "workflow_dispatch"}
    for check in [ci, workflow("docs-check")]:
        assert check["on"]["pull_request"] == {"branches": ["main"]}
        assert "workflow_dispatch" in check["on"]
        assert check["concurrency"]["cancel-in-progress"] == "${{ github.event_name == 'pull_request' }}"
        assert "github.event.pull_request.number || github.run_id" in check["concurrency"]["group"]
    assert ci["on"]["push"] == {"branches": ["main"], "tags": ["v*"]}
    assert ci["on"]["workflow_dispatch"] == ""
    assert set(ci["jobs"]) == {"test", "wheel-smoke", "windows-test"}
    assert ci["jobs"]["windows-test"]["runs-on"] == "windows-latest"
    assert any("uv run --locked pytest" in step.get("run", "") for step in ci["jobs"]["windows-test"]["steps"])
    native_event = "github.event_name == 'workflow_dispatch' || startsWith(github.ref, 'refs/tags/v')"
    assert ci["jobs"]["windows-test"]["if"] == native_event
    wheel_matrix = ci["jobs"]["wheel-smoke"]["strategy"]["matrix"]["runner"]
    assert native_event in wheel_matrix
    assert """'["ubuntu-latest","windows-latest","macos-15"]' || '["ubuntu-latest"]'""" in wheel_matrix
    assert ci["permissions"] == {"contents": "read"}
    download = next(step["with"] for step in ci["jobs"]["wheel-smoke"]["steps"]
                    if step.get("uses", "").startswith("actions/download-artifact@"))
    assert download == {"artifact-ids": "${{ needs.test.outputs.wheel_artifact_id }}",
                        "merge-multiple": "true", "path": "dist"}


@pytest.mark.parametrize(("workflow_name", "input_name", "environment"), [
    ("testpypi", "sha", "testpypi"),
    ("release", "tag", "pypi"),
])
def test_publish_workflow_permissions_and_artifact_contract(workflow_name, input_name, environment):
    plan = workflow(workflow_name)
    assert set(plan["on"]) == {"workflow_dispatch"}
    inputs = plan["on"]["workflow_dispatch"]["inputs"]
    assert set(inputs) == {input_name}
    assert inputs[input_name]["required"] == "true"
    assert plan["permissions"] == {}
    jobs = plan["jobs"]
    assert jobs["build"]["permissions"] == {"contents": "read", "actions": "read"}
    assert jobs["build"]["outputs"]["artifact_id"] == "${{ steps.artifact.outputs.artifact-id }}"
    assert jobs["build"]["steps"][1]["with"] == {"fetch-depth": "0", "persist-credentials": "false"}
    checks = jobs["build"]["steps"][2]["run"]
    assert "git merge-base --is-ancestor" in checks
    assert 'branch=main -f event=push -f head_sha=' in checks
    assert '.head_sha == $sha and .conclusion == "success"' in checks

    assert "bash scripts/check_native_ci.sh" in checks

    publish = jobs["publish"]
    assert publish["runs-on"] == "ubuntu-latest"
    assert publish["environment"]["name"] == environment
    expected_publish_perms = (
        {"contents": "read", "id-token": "write"} if workflow_name == "release" else {"id-token": "write"}
    )
    assert publish["permissions"] == expected_publish_perms
    steps = publish["steps"]
    assert not any("checkout" in step.get("uses", "") for step in steps)
    assert re.fullmatch(r"pypa/gh-action-pypi-publish@[0-9a-f]{40}", steps[-1]["uses"])
    assert steps[-1]["with"]["packages-dir"] == "release-dist/packages/"
    publishers = [publish]
    if workflow_name == "release":
        assert publish["needs"] == ["build", "github-release"]
        assert steps[-1]["with"]["attestations"] == "true"
        assert "repository-url" not in steps[-1]["with"]
        assert jobs["github-release"]["permissions"] == {"contents": "write"}
        assert 'test "$(git cat-file -t "$tag_ref")" = tag' in checks
        assert '"$tag_ref^{commit}"' in checks
        assert steps[-2]["env"]["GH_TOKEN"] == "${{ github.token }}"
        assert 'gh api "repos/$GITHUB_REPOSITORY/git/ref/tags/$RELEASE_TAG"' in steps[-2]["run"]
        assert '.object.sha == $object' in checks and '.object.sha == $object' in steps[-2]["run"]
        gh_release_run = jobs["github-release"]["steps"][-1]["run"]
        assert "--verify-tag" in gh_release_run
        assert "gh release view" in gh_release_run and ".digest == $wheel_sha" in gh_release_run and ".digest == $sdist_sha" in gh_release_run
        publishers.append(jobs["github-release"])
    else:
        assert publish["needs"] == "build"
        assert steps[-1]["with"]["repository-url"] == "https://test.pypi.org/legacy/"

    for job in publishers:
        download, verify = job["steps"][:2]
        assert download["with"] == {"artifact-ids": "${{ needs.build.outputs.artifact_id }}",
                                    "merge-multiple": "true", "path": "release-dist"}
        assert verify["env"]["MANIFEST_SHA256"] == "${{ needs.build.outputs.manifest_sha256 }}"
        assert 'sha256sum --check ../SHA256SUMS.txt' in verify["run"]


@pytest.mark.skipif(os.name == "nt" or not shutil.which("bash"), reason="release guard runs in POSIX Bash")
@pytest.mark.parametrize("workflow_name", ["testpypi", "release"])
def test_dispatch_guard_rejects_untrusted_events_and_inputs(workflow_name):
    guard = workflow(workflow_name)["jobs"]["build"]["steps"][0]["run"]
    env = {**os.environ, "GITHUB_REPOSITORY": "quantum-atlas-ai/qatlib-tools", "IS_PRIVATE": "false",
           "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF": "refs/heads/main",
           "SOURCE_SHA": "f" * 40, "RELEASE_TAG": "v1.0.0"}
    assert subprocess.run(["bash", "-e", "-c", guard], env=env).returncode == 0
    for key, value in (("IS_PRIVATE", "true"), ("GITHUB_REPOSITORY", "example/repo"),
                       ("GITHUB_EVENT_NAME", "pull_request"), ("GITHUB_REF", "refs/heads/topic"),
                       ("SOURCE_SHA" if workflow_name == "testpypi" else "RELEASE_TAG", "main")):
        assert subprocess.run(["bash", "-e", "-c", guard], env={**env, key: value}).returncode != 0

@pytest.mark.skipif(os.name == "nt" or not shutil.which("jq") or not shutil.which("bash"),
                    reason="release evidence is checked on the Linux publishing runner")
def test_release_accepts_only_complete_native_jobs_for_exact_source(tmp_path):
    import json

    sha = "a" * 40
    fake_gh = tmp_path / "gh"
    fake_gh.write_text('#!/bin/sh\ncase "$*" in *ci.yml/runs*) echo 11;; *) cat "$JOB_FIXTURE";; esac\n')
    fake_gh.chmod(0o755)
    fixture = tmp_path / "jobs.json"
    env = {**os.environ, "GITHUB_REPOSITORY": "org/tools", "JOB_FIXTURE": str(fixture),
           "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"]}
    names = ["Native Windows unit tests", "Wheel smoke (windows-latest, Python 3.12)",
             "Wheel smoke (macos-15, Python 3.12)"]
    jobs = [dict(name=name, conclusion="success", head_sha=sha) for name in names]

    def accepts(items):
        fixture.write_text(json.dumps([{"jobs": items}]))
        return subprocess.run(["bash", str(WORKFLOWS.parents[1] / "scripts/check_native_ci.sh"), sha],
                              env=env, capture_output=True).returncode == 0

    assert accepts(jobs)
    assert not accepts(jobs[:2])
    assert not accepts([*jobs[:2], {**jobs[2], "conclusion": "skipped"}])
    assert not accepts([*jobs[:2], {**jobs[2], "head_sha": "b" * 40}])


@pytest.mark.parametrize("workflow_name", ["docs", "docs-check"])
def test_persistent_runner_reuses_local_npm_cache(workflow_name):
    steps = workflow(workflow_name)["jobs"]["build"]["steps"]
    setup = next(step for step in steps if step.get("uses", "").startswith("actions/setup-node@"))
    assert "if" not in setup and setup["with"]["node-version"] == "22"
    assert setup["with"]["cache"] == "${{ runner.environment == 'github-hosted' && 'npm' || '' }}"
