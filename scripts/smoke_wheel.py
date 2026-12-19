"""Check the installed wheel outside source and Lean workspaces."""

import argparse
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys


def main() -> None:
    if not __debug__ or os.environ.get("PYTHONOPTIMIZE", "0") not in ("", "0"):
        raise SystemExit("Wheel checks require Python assertions. Disable optimization.")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wheel", type=Path)
    parser.add_argument("--workdir", type=Path, required=True)
    parser.add_argument("--version", required=True)
    args = parser.parse_args()

    wheel = args.wheel.resolve(strict=True)
    workdir = args.workdir.resolve()
    checkout = Path(__file__).resolve().parents[1]
    if workdir == checkout or workdir.exists():
        parser.error("--workdir must be a new directory")
    workdir.mkdir()
    cwd = workdir / "empty"
    cwd.mkdir()
    env = {**os.environ, "PYTHONUTF8": "1"}
    # Keep the package cache available when isolating Qatlib's own storage.
    cache = subprocess.check_output(["uv", "cache", "dir"], text=True).strip()
    env["UV_CACHE_DIR"] = str(Path(cache).resolve())
    for key in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"):
        env.pop(key, None)
    for key in ("QATLIB_HOME", "XDG_CACHE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_RUNTIME_DIR"):
        env[key] = str(workdir / key)

    venv = workdir / "venv"
    bin_dir = venv / ("Scripts" if os.name == "nt" else "bin")
    suffix = ".exe" if os.name == "nt" else ""
    python = bin_dir / f"python{suffix}"
    subprocess.run(["uv", "venv", "--python", sys.executable, str(venv)], cwd=cwd, env=env, check=True)
    subprocess.run(["uv", "pip", "install", "--python", str(python), str(wheel)], cwd=cwd, env=env, check=True)
    subprocess.run(["uv", "pip", "check", "--python", str(python)], cwd=cwd, env=env, check=True)

    def call(*command: str, code=0, stdin=None) -> bytes:
        result = subprocess.run([str(bin_dir / f"{command[0]}{suffix}"), *command[1:]],
                                cwd=cwd, env=env, input=stdin, capture_output=True)
        assert result.returncode == code, (command, result.stdout, result.stderr)
        return result.stdout

    assert sorted(path.name for path in bin_dir.glob("qatlib*")) == [f"qatlib{suffix}"]
    assert call("qatlib", "--help") == call("python", "-m", "qatlib", "--help")
    assert call("qatlib", "--version").decode().strip() == f"qatlib {args.version}"
    assert call("qatlib", "-V") == call("qatlib", "--version")
    assert call("python", "-m", "qatlib", "--version") == call("qatlib", "--version")
    for group in ("init", "runner", "prepare", "build", "check", "run", "doctor", "retrieve",
                  "pr", "cache", "docs", "skills"):
        assert call("qatlib", group, "--help")
    # Exercise the resources shipped by the wheel without invoking a compiler.
    seed = checkout / "src" / "qatlib" / "init" / "templates"
    packages = json.loads((seed / "qatlib-manifest.json").read_bytes())["packages"]
    dependency, = [item for item in packages if not item["inherited"]]
    plan = json.loads(call("qatlib", "init", "Demo", "--dry-run", "--json"))
    assert plan["toolchain"] == (seed / "lean-toolchain").read_text(encoding="utf-8").strip()
    assert plan["qatlib_revision"] == dependency["rev"] == dependency["inputRev"]
    assert not (cwd / "Demo").exists()
    for action in ("doctor", "maintain", "render", "preflight"):
        assert call("qatlib", "runner", action, "--help")
    runner_status = cwd / "status.json"
    runner_args = ("qatlib", "runner", "doctor", "--snapshot", str(runner_status), "--json")
    assert json.loads(call(*runner_args, code=69))["data"]["reasons"] == ["snapshot_missing"]
    sampled = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    runner_status.write_text(json.dumps({"schema_version": 1, "sampled_at": sampled, "health": "healthy",
                                         "maintenance": {"state": "completed"}}), encoding="utf-8")
    runner_status.chmod(0o600)
    assert json.loads(call(*runner_args))["data"]["state"] == "healthy"
    manual = checkout / "README.md"
    assert call("qatlib", "docs") == manual.read_bytes()
    assert call("qatlib", "docs", "--lang", "en") == (checkout / "README.en.md").read_bytes()
    for language, directory in (("zh", checkout / "docs"), ("en", checkout / "docs" / "en")):
        topics = call("qatlib", "docs", "--lang", language, "--list").decode("utf-8").splitlines()
        assert topics == [path.stem for path in sorted(directory.glob("*.md"))]
        assert call("qatlib", "docs", "--lang", language, "quickstart") == (directory / "quickstart.md").read_bytes()
    skill = Path(call("qatlib", "docs", "--skill-path").decode("utf-8").strip())
    assert skill.is_relative_to(venv) and skill.is_file()
    assert call("qatlib", "docs", "--skill-path", "qatlib").decode("utf-8").strip() == str(skill)

    project = cwd / "project"
    project.mkdir()
    (project / "lakefile.toml").write_text('name = "Demo"\n[[lean_lib]]\nname = "Demo"\n', encoding="utf-8")
    (project / "Demo.lean").write_text("def wheelSmoke : Nat := 42\n", encoding="utf-8")
    project_options = ("-C", str(project), "--json")
    missing = json.loads(call("qatlib", "retrieve", "query", "wheelSmoke", *project_options, code=69))
    assert missing["category"] == "index_unavailable"
    index = json.loads(call("qatlib", "retrieve", "index", *project_options))
    assert index["data"]["files"] == 1
    query = json.loads(call("qatlib", "retrieve", "query", "wheelSmoke", *project_options))
    assert query["data"]["results"][0]["source_fqn"] == "wheelSmoke"
    assert not (project / ".lake").exists()

    call("python", "-c", "from importlib.util import find_spec; "
         "from qatlib.retrieve import literature, literature_query, literature_mcp; "
         "assert find_spec('mcp') is None and find_spec('jsonschema') is None")
    curation = cwd / "curation.json"
    curation.write_text(json.dumps({
        "schema_version": 1, "source_repository": "https://github.com/example/demo",
        "source_commit": "a" * 40, "source_date": "2025-01-01",
        "lean_toolchain": "leanprover/lean4:v4.35.0", "dependency_lock_sha256": "b" * 64,
        "scope": "Empty curation for installed-wheel testing.", "papers": [],
    }), encoding="utf-8")
    snapshot = cwd / "literature"
    literature_cli = ("qatlib", "retrieve", "literature")
    exported = json.loads(call(*literature_cli, "export", str(curation), "--to", str(snapshot),
                               "--curation-sha256", sha256(curation.read_bytes()).hexdigest(), "--json"))
    selectors = ("--snapshot", str(snapshot), "--snapshot-id", exported["data"]["snapshot_id"])
    looked_up = json.loads(call(*literature_cli, "lookup", "2411.00001", *selectors, "--json"))
    assert looked_up["data"]["status"] == "NO_MATCH"
    requests = [
        {"id": 1, "method": "initialize",
         "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "smoke", "version": "1"}}},
        {"method": "notifications/initialized"},
        {"id": 2, "method": "tools/list"},
        {"id": 3, "method": "tools/call", "params": {"name": "qatlib_lookup_paper", "arguments": {"identifier": "2411.00001"}}},
    ]
    stdin = b"".join((json.dumps({"jsonrpc": "2.0", **request}) + "\n").encode("utf-8") for request in requests)
    replies = list(map(json.loads, call(*literature_cli, "serve-mcp", *selectors, stdin=stdin).splitlines()))
    assert [message["id"] for message in replies] == [1, 2, 3]
    assert len(replies[1]["result"]["tools"]) == 3
    assert replies[2]["result"]["structuredContent"] == looked_up["data"]

    call("python", "-c", "from qatlib_env import workspace; from qatlib.env import workspace as current; "
         "from qatlib_forge.repo_api import RepoRef; from qatlib.project.repo_ref import RepoRef as ref; "
         "from qatlib_search.retrieve import query; from qatlib.retrieve.index import query as retrieve; "
         "assert workspace is current and RepoRef is ref and query is retrieve")
    doctor = json.loads(call("qatlib", "doctor", "--json", code=78))
    assert doctor["category"] == "toolchain_missing" and not doctor["retryable"]
    print(f"Installed wheel smoke checks passed for {wheel.name}")


if __name__ == "__main__":
    main()
