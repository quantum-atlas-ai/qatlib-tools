"""Guard locked editable installation and the independent distribution checks."""

import tomllib
from pathlib import Path

import yaml
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

ROOT = Path(__file__).resolve().parents[1]


def test_project_backend_and_editable_helper_are_in_the_locked_environment():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    packages = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))["package"]
    locked = {p["name"]: p for p in packages}
    root = locked[project["project"]["name"]]
    runtime = {p["name"] for p in root["dependencies"]}
    build = {p["name"] for p in root["dev-dependencies"]["build"]}
    dev = {p["name"] for p in root["dev-dependencies"]["dev"]}
    assert {"editables", "hatchling"} <= build <= dev
    assert runtime.isdisjoint({"editables", "hatchling"})
    # Hatchling requests this additional PEP 660 helper when building an editable.
    for value in [*project["build-system"]["requires"], "editables~=0.3"]:
        requirement = Requirement(value)
        name = canonicalize_name(requirement.name)
        assert name in runtime | dev
        assert locked[name]["version"] in requirement.specifier


def test_ci_installs_the_locked_backend_before_an_offline_editable_build():
    jobs = yaml.load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)[
        "jobs"
    ]
    for platform, tests in [
        ("test", "uv run --no-sync python -m pytest"),
        ("windows-test", "uv run --locked pytest"),
    ]:
        steps = [s["run"] for s in jobs[platform]["steps"] if "run" in s]
        start = steps.index("uv sync --locked --no-install-project")
        assert steps[start + 1] == "uv sync --locked --no-build-isolation-package qatlib --offline"
        (test,) = [i for i, command in enumerate(steps) if command.startswith(tests)]
        assert start + 1 < test
        if platform == "test":
            build = steps.index("uv build --no-build-isolation --python .venv/bin/python --offline")
            assert steps.index("uv lock --check") < start < build < test
            assert any("scripts/smoke_wheel.py" in command for command in steps[test + 1 :])


def test_self_hosted_jobs_do_not_prefetch_the_hosted_uv_installer():
    ci = yaml.load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    local = "./.github/actions/setup-hosted-uv"
    for job, inputs in (
        ("test", {"enable-cache": "true"}),
        ("wheel-smoke", {"enable-cache": "false", "python-version": "${{ env.UV_PYTHON }}"}),
    ):
        steps = ci["jobs"][job]["steps"]
        # Even a false step condition cannot prevent job setup downloading a remote action.
        assert not any(s.get("uses", "").startswith("astral-sh/setup-uv@") for s in steps)
        [checkout] = [s for s in steps if s.get("uses", "").startswith("actions/checkout@")]
        [install] = [s for s in steps if s.get("uses") == local]
        assert checkout["with"]["persist-credentials"] == "false"
        assert checkout["with"]["ref"] == "${{ github.event.pull_request.head.sha || github.sha }}"
        assert install["if"] == "runner.environment == 'github-hosted'"
        assert install["with"] == inputs
        first_uv = next(i for i, s in enumerate(steps) if s.get("run", "").startswith("uv "))
        assert steps.index(checkout) < steps.index(install) < first_uv

    action = yaml.load((ROOT / local / "action.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    assert action["runs"]["using"] == "composite"
    assert action["inputs"]["python-version"]["default"] == ""
    [setup] = action["runs"]["steps"]
    assert setup == {
        "uses": "astral-sh/setup-uv@d4b2f3b6ecc6e67c4457f6d3e41ec42d3d0fcb86",
        "with": {
            "enable-cache": "${{ inputs.enable-cache }}",
            "python-version": "${{ inputs.python-version }}",
        },
    }
