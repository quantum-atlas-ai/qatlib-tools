"""Use real local archives in tiny temporary projects."""
import json
from pathlib import Path

import pytest
from qatlib.env import checkpoint


def project(directory):
    (directory / "Example").mkdir(parents=True)
    (directory / "lean-toolchain").write_text("leanprover/lean4:v4.35.0\n")
    (directory / "lakefile.toml").write_text('name="Example"\n[[lean_lib]]\nname="Example"\n')
    (directory / "lake-manifest.json").write_text('{"packages":[]}')
    for module in ("A", "B"):
        (directory / "Example" / (module + ".lean")).write_text(f"def value{module} := 1\n")
    return directory


def outputs(directory, module):
    base = directory / ".lake/build"
    return [base / "lib/lean/Example" / (module + suffix) for suffix in
            (".olean", ".olean.private", ".ilean", ".trace")] + [base / "ir/Example" / (module + ".c")]


@pytest.mark.parametrize("existing", range(5))
@pytest.mark.parametrize("same_bytes", [True, False])
def test_partial_restore_never_combines_different_artifacts(tmp_path, existing, same_bytes):
    source, target = project(tmp_path / "old"), project(tmp_path / "fresh")
    env = {"LAKE_CACHE_DIR": str(tmp_path / "cache")}
    for module in ("A", "B"):
        for path in outputs(source, module):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"depHash": module}) if path.suffix == ".trace" else module)
    assert checkpoint.capture(source, env)["modules"] == 2
    files = outputs(target, "A")
    prior = files[existing]
    prior.parent.mkdir(parents=True)
    data = outputs(source, "A")[existing].read_bytes() if same_bytes else b"local"
    prior.write_bytes(data)
    for _ in range(2):
        receipt = checkpoint.restore(target, env)
        assert prior.read_bytes() == data
        assert all(p.exists() for p in outputs(target, "B"))
        assert all(p.exists() == same_bytes for p in files if p != prior)
        assert receipt["modules"] == (2 if same_bytes else 1)
        assert receipt.get("conflicting_modules", 0) == int(not same_bytes)
